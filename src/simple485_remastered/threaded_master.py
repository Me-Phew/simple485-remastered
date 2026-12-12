"""Provides a thread-safe, synchronous Master implementation."""

import logging
import threading
import time

import serial

from .core import DEFAULT_TRANSCEIVER_TOGGLE_TIME_S
from .exceptions import MaxRetriesExceededException
from .master import DEFAULT_MAX_RETRIES, DEFAULT_RESPONSE_TIMEOUT_MS, Master
from .models import ReceivedMessage, Request, Response


class ThreadedMaster(Master):
    """A thread-safe, synchronous implementation of the Master node.

    This class wraps the asynchronous logic of the base `Master` to provide a
    simple, blocking request/response model suitable for multithreaded
    applications.

    The intended usage is to call the `start()` method
    and then call `send_request()` from the other threads
    to send a request and block until a response is received or a timeout occurs.
    When done call the `stop()` method to cleanly shut down the background thread.

    Attributes:
        _request_lock (threading.Lock): Ensures only one request can be active
            at a time across all threads.
        _response_event (threading.Event): Used to signal the completion of a
            request (either by response or timeout) from the background thread
            to the waiting request thread.
        _response_message (Optional[ReceivedMessage]): Stores the response from
            the background thread.
    """

    def __init__(
        self,
        *,
        interface: serial.Serial,
        transceiver_toggle_time_s: float | None = DEFAULT_TRANSCEIVER_TOGGLE_TIME_S,
        transmit_mode_pin: int | None = None,
        use_rts_for_transmit_mode: bool = False,
        tx_active_high: bool = True,
        request_timeout_ms: int = DEFAULT_RESPONSE_TIMEOUT_MS,
        max_request_retries: int = DEFAULT_MAX_RETRIES,
        raise_on_response_error: bool = True,
        log_level: int = logging.INFO,
    ):
        """Initializes the ThreadedMaster.

        Args:
            interface (serial.Serial): A pre-configured pySerial interface
            transceiver_toggle_time_s (Optional[float]): The time in seconds to wait for
                the RS485 transceiver to switch between transmit and receive modes.
            transmit_mode_pin (Optional[int]): The BCM GPIO pin number used to
                control the transmit enable on an RS485 transceiver.
            use_rts_for_transmit_mode (bool): If True, uses the RTS line for
                controlling the RS485 transceiver.
            tx_active_high (bool): If True, the transmit mode is active when
                the transmit mode pin or RTS line is high. Otherwise, it is active low.
            request_timeout_ms (int): Default time to wait for a response
            max_request_retries (int): Default number of retries for a request
            raise_on_response_error (bool): If True, a `MaxRetriesExceededException`
                is raised on a final timeout. If False, a `Response` object with
                `success=False` is returned instead
            log_level (int): The logging level for this instance

        Raises:
            ValueError: If the transceiver toggle time is not a positive float.
            ValueError: If `transmit_mode_pin` and `use_rts_for_transmit_mode` are used at the same time.
            ImportError: If a `transmit_mode_pin` is specified but the
                `lgpio` library cannot be imported.
        """
        super().__init__(
            interface=interface,
            transceiver_toggle_time_s=transceiver_toggle_time_s,
            transmit_mode_pin=transmit_mode_pin,
            use_rts_for_transmit_mode=use_rts_for_transmit_mode,
            tx_active_high=tx_active_high,
            request_timeout_ms=request_timeout_ms,
            max_request_retries=max_request_retries,
            log_level=log_level,
        )

        self._raise_on_response_error = raise_on_response_error

        # Threading primitives for synchronous request/response handling
        self._request_lock = threading.Lock()
        self._response_event = threading.Event()

        # Shared state to pass results from the background thread to the foreground
        self._response_message: ReceivedMessage | None = None
        self._elapsed_ms: int | None = None
        self._number_of_retries: int | None = None

        self._is_running = False
        self._communications_thread_started_event = threading.Event()
        self._communications_thread: threading.Thread | None = None

    def start(self) -> None:
        """Starts the threaded master instance.

        Initializes the serial interface and starts the I/O processing loop.
        This method will block until the background thread is fully running and ready
        to accept requests.

        Raises:
            RuntimeError: If the master is already running.
        """
        if self._is_running:
            raise RuntimeError("The master is already running.")

        self._logger.info("Starting master...")
        self._communications_thread = threading.Thread(target=self._run_loop, daemon=True)
        self._communications_thread.start()

        # Wait for the background thread to confirm it's initialized and running
        if not self._communications_thread_started_event.wait(timeout=5.0):
            raise RuntimeError("Background communication thread failed to start.")
        self._logger.info("Master started successfully.")

    def stop(self):
        """Stops the threaded master instance gracefully.

        Signals the thread to terminate and waits for it to shut down cleanly.
        The communications thread closes the bus itself when its loop ends. The
        bus is closed here only if that thread does not exit in time.
        """
        if not self._is_running or self._communications_thread is None:
            return

        self._logger.info("Stopping master...")
        self._is_running = False

        # Unblock any waiting request thread to allow it to exit if we're stopping while a request is in-flight
        self._response_event.set()

        if threading.current_thread() is not self._communications_thread:
            self._communications_thread.join(timeout=5.0)  # Wait for the thread to finish

            if self._communications_thread.is_alive():
                self._logger.error("Communications thread did not exit cleanly! Closing the bus anyway.")
                try:
                    self.close()
                except Exception:
                    self._logger.exception("Error closing serial during stop")

        self._communications_thread = None
        self._logger.info("Master stopped.")

    def send_request(
        self, address: int, payload: bytes, *, timeout_ms: int | None = None, max_retries: int | None = None
    ) -> Response:
        """Sends a request and blocks until a response is received or the request times out.

        This method is thread-safe and is the primary way for application code
        to interact with the bus.

        Note: A response's `success` field is `True` if *any* reply is received.
        The caller is responsible for inspecting the response payload to determine
        if the request was logically successful.

        Args:
            address (int): The destination slave address
            payload (bytes): The data payload to send
            timeout_ms (int, optional): Response timeout for this request.
                The master's default is used when omitted.
            max_retries (int, optional): Extra attempts after the first.
                The master's default is used when omitted.

        Returns:
            Response: A `Response` object detailing the outcome of the request.

        Raises:
            MaxRetriesExceededException: If `raise_on_response_error` is True, and
                the request times out after all retries.
            RuntimeError: If the master is not running,
                or if an internal state error occurs with the threading event.
        """
        if not self._is_running:
            raise RuntimeError("The master is not running. Call start() first.")

        with self._request_lock:
            if not self._is_running:
                raise RuntimeError("The master was stopped before the request could be sent.")

            # Clear previous response state
            self._response_event.clear()
            self._response_message = None

            effective_timeout_ms = timeout_ms if timeout_ms is not None else self._request_timeout_ms
            effective_max_retries = max_retries if max_retries is not None else self._max_request_retries
            self._send_request(address, payload, timeout=effective_timeout_ms, max_retries=effective_max_retries)
            self._logger.info(f"Sent request to address {address}, waiting for response...")

            # Calculate a generous maximum wait time for the event
            all_retries_timeout_ms = effective_timeout_ms * (effective_max_retries + 1)
            max_wait_seconds = (all_retries_timeout_ms / 1000) + 0.5  # Add a small buffer

            event_was_set = self._response_event.wait(max_wait_seconds)

            # --- Process the result after the event is set or times out ---

            if not event_was_set:
                # This should ideally never happen if the background thread is running
                raise RuntimeError("Bad internal state: request response event was never set by the background thread.")

            if self._response_message is None:
                # This indicates a timeout handled by _handle_max_retries_exceeded
                response = Response(
                    success=False,
                    failure_reason=(
                        f"No response received from address {address} after {self._number_of_retries} retries."
                    ),
                    retry_count=self._number_of_retries,
                )
                self._logger.error(response.failure_reason)

                if self._raise_on_response_error:
                    raise MaxRetriesExceededException(response)
                return response

            # A valid response was received
            return Response(
                success=True,
                length=self._response_message.length,
                rtt=self._elapsed_ms,
                payload=self._response_message.payload,
                retry_count=self._number_of_retries,
            )

    def _run_loop(self) -> None:
        """The main loop for the background communication thread.

        This method is the target of the internal `threading.Thread`. It runs an
        infinite loop that continuously processes the bus I/O.
        """
        self._is_running = True
        try:
            self._logger.info("Background communication loop starting")
            self.open()
            self._communications_thread_started_event.set()  # Signal that we are ready

            while self._is_running:
                self._loop()
                time.sleep(0.005)  # Prevent busy-waiting

        finally:
            self.close()
            self._communications_thread_started_event.clear()
            self._is_running = False
            self._logger.info("Background communication loop stopped")

    def _handle_response(self, request: Request, message: ReceivedMessage, elapsed_ms: int | None = None) -> None:
        """Handles a valid response received by the background thread.

        This method stores the received message and its metadata, then sets the
        response event to unblock the waiting request thread.

        Args:
            request (Request): The original request that was sent
            message (ReceivedMessage): The response message from the slave
            elapsed_ms (Optional[int]): The round-trip time for the request
        """
        self._logger.info(f"Response received. Payload: {message.payload.hex()}")
        self._response_message = message
        self._elapsed_ms = elapsed_ms
        self._number_of_retries = request.retry_count
        self._response_event.set()

    def _handle_max_retries_exceeded(self, request: Request) -> None:
        """Handles the failure of a request after all retries are exhausted.

        This method is called by the background thread. It clears the response
        data and sets the response event to unblock the waiting request thread,
        signaling a timeout.

        Args:
            request (Request): The request that has ultimately failed.
        """
        self._logger.warning("Request timed out after all retries.")
        self._response_message = None
        self._elapsed_ms = None
        self._number_of_retries = request.retry_count
        self._response_event.set()
