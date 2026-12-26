"""Provides a thread-safe, synchronous Master implementation."""

import logging
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field

import serial

from .core import DEFAULT_TRANSCEIVER_TOGGLE_TIME_S
from .exceptions import (
    BroadcastNotSentException,
    BusUnavailableException,
    MaxRetriesExceededException,
    RequestPreemptedException,
)
from .master import DEFAULT_MAX_RETRIES, DEFAULT_RESPONSE_TIMEOUT_MS, Master
from .models import OutgoingMessage, ReceivedMessage, Request, Response
from .protocol import BROADCAST_ADDRESS, LINE_READY_TIME_MS
from .utils import get_milliseconds

#: Default time (ms) for a broadcast to leave the port.
DEFAULT_BROADCAST_TIMEOUT_MS = 2000

#: Default time (ms) for a priority broadcast to leave the port.
DEFAULT_PRIORITY_BROADCAST_TIMEOUT_MS = 1500

#: How many times a priority broadcast goes out. Nobody acknowledges a broadcast, and a late answer
#: to the preempted request can collide with the first copy. The collision can leave the receivers
#: in the middle of a packet, so that they swallow the second copy too.
PRIORITY_BROADCAST_COPIES = 3

#: Idle time (ms) between the copies. It is longer than LINE_READY_TIME_MS, so a slave with a late
#: answer sends it in the gap, and the next copy waits until that answer is over.
PRIORITY_BROADCAST_GAP_MS = 30

#: A communications thread that has not finished a loop for this long (ms) is stuck.
MAX_LOOP_TIME_MS = 3000

#: After this many failed writes in a row the bus has failed, even if the port can still be read.
MAX_FAILED_WRITES = 5

#: The writes must also fail for this long (ms). A port that refuses them at once uses up
#: MAX_FAILED_WRITES within a few loops, and a short fault of the adapter must not end the bus.
MIN_WRITE_FAILURE_TIME_MS = 1000

#: Extra time (ms) a caller gives the communications thread to report the result.
_REPORT_TIME_MS = 500

#: Extra time (ms) for the communications thread when its report of a request is late. When the computer
#: stood still, the caller can wake up first and find its time used up. A thread that works reports at once.
_CATCH_UP_TIME_MS = 500


@dataclass(eq=False)
class _Broadcast:
    """A broadcast on its way from the calling thread to the port."""

    payload: bytes
    deadline_ms: int
    is_priority: bool
    messages: list[OutgoingMessage] = field(default_factory=list)
    done: threading.Event = field(default_factory=threading.Event)
    error: Exception | None = None
    is_abandoned: bool = False

    def finish(self, error: Exception | None = None) -> None:
        self.error = error
        self.done.set()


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
        _bus_lock (threading.Lock): Held by the background thread for each pass of
            its loop, and by a request thread while it queues its request.
        _broadcasts_lock (threading.Lock): Guards the list of new broadcasts and the
            number of priority broadcasts. Never held during I/O, so a priority
            broadcast does not wait for anything.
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
        self._request_error: Exception | None = None

        self._bus_lock = threading.Lock()
        self._broadcasts_lock = threading.Lock()
        self._new_broadcasts: list[_Broadcast] = []
        self._queued_broadcasts: list[_Broadcast] = []
        self._priority_broadcast_count = 0
        self._command = threading.local()
        self._last_loop_ms = 0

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
        # The communications thread releases every waiting caller when its loop ends.
        self._is_running = False

        if threading.current_thread() is not self._communications_thread:
            self._communications_thread.join(timeout=5.0)  # Wait for the thread to finish

            if self._communications_thread.is_alive():
                self._logger.error("Communications thread did not exit cleanly! Closing the bus anyway.")
                self._release_callers(BusUnavailableException("The master was stopped."))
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
            BusUnavailableException: If the bus is not running, or stops while
                the request is in progress.
            RequestPreemptedException: If a priority broadcast took the place of this request.
        """
        self._require_running_bus()

        with self.preemptible_command(), self._request_lock:
            effective_timeout_ms = timeout_ms if timeout_ms is not None else self._request_timeout_ms
            effective_max_retries = max_retries if max_retries is not None else self._max_request_retries

            self._acquire_bus()
            try:
                with self._broadcasts_lock:
                    self._require_not_preempted()

                # Clear previous response state
                self._response_event.clear()
                self._response_message = None
                self._request_error = None
                self._send_request(address, payload, timeout=effective_timeout_ms, max_retries=effective_max_retries)
            finally:
                self._bus_lock.release()
            self._logger.info(f"Sent request to address {address}, waiting for response...")

            # Calculate a generous maximum wait time for the event
            all_retries_timeout_ms = effective_timeout_ms * (effective_max_retries + 1)
            max_wait_seconds = (all_retries_timeout_ms + _REPORT_TIME_MS) / 1000

            event_was_set = self._response_event.wait(max_wait_seconds) or self._response_event.wait(
                _CATCH_UP_TIME_MS / 1000
            )

            # --- Process the result after the event is set or times out ---

            if not event_was_set:
                # The background thread reports every outcome, so it is stuck.
                raise BusUnavailableException("The communications thread did not report the result of the request.")

            if self._request_error is not None:
                raise self._request_error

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

    def send_broadcast(self, payload: bytes, *, timeout_ms: int = DEFAULT_BROADCAST_TIMEOUT_MS) -> None:
        """Sends a broadcast and blocks until it has left the port.

        Args:
            payload (bytes): The data payload to send
            timeout_ms (int): Time for the broadcast to leave the port

        Raises:
            BusUnavailableException: If the bus is not running.
            BroadcastNotSentException: If the line was not free in time.
            RequestPreemptedException: If a priority broadcast took the place of this one.
        """
        with self.preemptible_command():
            self._broadcast(payload, timeout_ms=timeout_ms, is_priority=False)

    def send_priority_broadcast(
        self, payload: bytes, *, timeout_ms: int = DEFAULT_PRIORITY_BROADCAST_TIMEOUT_MS
    ) -> None:
        """Sends a broadcast ahead of everything else and blocks until it has left the port.

        The active request is given up together with its retries, the output queue is
        emptied, and commands that already wait for their turn are rejected. All of them
        get a `RequestPreemptedException`. Commands sent later follow the broadcast.

        The broadcast goes out several times, see `PRIORITY_BROADCAST_COPIES`, so the slaves
        must accept repeated copies.

        Args:
            payload (bytes): The data payload to send
            timeout_ms (int): Time for the broadcast to leave the port

        Raises:
            BusUnavailableException: If the bus is not running.
            BroadcastNotSentException: If the line was not free in time.
        """
        self._broadcast(payload, timeout_ms=timeout_ms, is_priority=True)

    @contextmanager
    def preemptible_command(self) -> Generator[None]:
        """Marks the moment the calling thread received a command.

        A priority broadcast sent after this moment rejects everything the thread sends
        inside the block. Wrap a wait of your own, such as a lock, that comes before
        `send_request` or `send_broadcast`. A nested block keeps the outer moment.
        """
        if getattr(self._command, "received_at", None) is not None:
            yield
            return

        with self._broadcasts_lock:
            self._command.received_at = self._priority_broadcast_count
        try:
            yield
        finally:
            self._command.received_at = None

    def is_bus_running(self) -> bool:
        """Tells whether the communications thread is alive, not stuck, and the port is open."""
        thread = self._communications_thread
        return (
            self._is_running
            and thread is not None
            and thread.is_alive()
            and self.is_open()
            and get_milliseconds() - self._last_loop_ms <= MAX_LOOP_TIME_MS
        )

    def _require_running_bus(self) -> None:
        if not self.is_bus_running():
            raise BusUnavailableException("The bus is not running.")

    def _require_not_preempted(self) -> None:
        """Called with `_broadcasts_lock` held."""
        if self._command.received_at != self._priority_broadcast_count:
            raise RequestPreemptedException("A priority broadcast was sent while the command was waiting.")

    def _acquire_bus(self) -> None:
        """Takes `_bus_lock` unless the bus stops in the meantime."""
        if not self._bus_lock.acquire(timeout=MAX_LOOP_TIME_MS / 1000):
            raise BusUnavailableException("The communications thread is stuck.")
        if not self._is_running:
            self._bus_lock.release()
            raise BusUnavailableException("The bus stopped before the request could be sent.")

    def _broadcast(self, payload: bytes, *, timeout_ms: int, is_priority: bool) -> None:
        self._require_running_bus()

        broadcast = _Broadcast(payload, deadline_ms=get_milliseconds() + timeout_ms, is_priority=is_priority)
        with self._broadcasts_lock:
            if not self._is_running:
                raise BusUnavailableException("The bus stopped before the broadcast could be sent.")
            if is_priority:
                self._priority_broadcast_count += 1
            else:
                self._require_not_preempted()
            self._new_broadcasts.append(broadcast)

        if not broadcast.done.wait((timeout_ms + _REPORT_TIME_MS) / 1000):
            # If the thread comes back, it drops the broadcast instead of sending it late.
            broadcast.is_abandoned = True
            raise BusUnavailableException("The communications thread did not report the result of the broadcast.")

        if broadcast.error is not None:
            raise broadcast.error
        self._logger.info("Sent broadcast message.")

    def _run_loop(self) -> None:
        """The main loop for the background communication thread.

        This method is the target of the internal `threading.Thread`. It runs an
        infinite loop that continuously processes the bus I/O.
        """
        self._is_running = True
        try:
            self._logger.info("Background communication loop starting")
            self.open()
            self._last_loop_ms = get_milliseconds()
            self._communications_thread_started_event.set()  # Signal that we are ready

            while self._is_running:
                with self._bus_lock:
                    self._finish_broadcasts()
                    self._queue_new_broadcasts()
                    self._loop()
                    self._finish_broadcasts()
                    if (
                        self._bus.get_failed_writes() >= MAX_FAILED_WRITES
                        and self._bus.get_write_failure_time_ms() >= MIN_WRITE_FAILURE_TIME_MS
                    ):
                        raise BusUnavailableException("The port does not accept data.")
                self._last_loop_ms = get_milliseconds()
                time.sleep(0.005)  # Prevent busy-waiting

        except Exception:
            self._logger.exception("The bus failed. Background communication loop is ending")
        finally:
            with self._broadcasts_lock:
                self._is_running = False
            self._release_callers(BusUnavailableException("The bus stopped."))
            self.close()
            self._communications_thread_started_event.clear()
            self._logger.info("Background communication loop stopped")

    def _queue_new_broadcasts(self) -> None:
        """Moves the broadcasts from the calling threads to the output queue."""
        with self._broadcasts_lock:
            new_broadcasts, self._new_broadcasts = self._new_broadcasts, []

        for broadcast in new_broadcasts:
            if broadcast.is_abandoned:
                continue
            try:
                if broadcast.is_priority:
                    waiting_copies = self._preempt(broadcast.payload)
                    broadcast.messages = [
                        self._bus.queue_message(BROADCAST_ADDRESS, broadcast.payload, idle_time_ms=idle_time_ms)
                        for idle_time_ms in (
                            LINE_READY_TIME_MS,
                            *[PRIORITY_BROADCAST_GAP_MS] * (PRIORITY_BROADCAST_COPIES - 1),
                        )
                    ]
                    for waiting_copy in waiting_copies:
                        waiting_copy.messages = broadcast.messages
                    self._queued_broadcasts = waiting_copies
                else:
                    broadcast.messages = [self._bus.queue_message(BROADCAST_ADDRESS, broadcast.payload)]
            except ValueError as e:
                broadcast.finish(e)
                continue
            self._queued_broadcasts.append(broadcast)

    def _preempt(self, payload: bytes) -> list[_Broadcast]:
        """Gives up everything that waits for the bus, in favour of a priority broadcast.

        Returns the priority broadcasts with the same payload that have not been sent yet. The new
        broadcast does their job too, so they are to share its messages and its result.
        """
        self._bus.discard_all_unsent()

        waiting_copies: list[_Broadcast] = []
        for broadcast in self._queued_broadcasts:
            if any(message.is_sent for message in broadcast.messages):
                broadcast.finish()
            elif broadcast.is_priority and broadcast.payload == payload:
                waiting_copies.append(broadcast)
            else:
                broadcast.finish(RequestPreemptedException("A priority broadcast took the place of this broadcast."))
        self._queued_broadcasts = []

        if self._active_request is not None:
            self._logger.warning(f"Giving up the request to {self._active_request.dst_address}.")
            self._fail_active_request(RequestPreemptedException("A priority broadcast took the place of the request."))

        return waiting_copies

    def _finish_broadcasts(self) -> None:
        """Reports the broadcasts that have left the port, and drops those that are out of time."""
        for broadcast in list(self._queued_broadcasts):
            if not all(message.is_sent for message in broadcast.messages):
                if get_milliseconds() < broadcast.deadline_ms and not broadcast.is_abandoned:
                    continue
                if not any(
                    other is not broadcast and other.messages is broadcast.messages for other in self._queued_broadcasts
                ):
                    self._bus.discard_messages(broadcast.messages)

            self._queued_broadcasts.remove(broadcast)
            if any(message.is_sent for message in broadcast.messages):
                broadcast.finish()
            else:
                self._logger.error("Broadcast was not sent in time. Dropping it.")
                broadcast.finish(BroadcastNotSentException("The line was not free in time."))

    def _fail_active_request(self, error: Exception) -> None:
        """Ends the active request, if there is one, with an error for its caller."""
        self._active_request = None
        self._request_error = error
        self._response_event.set()

    def _release_callers(self, error: Exception) -> None:
        """Ends everything in progress when the bus stops."""
        with self._broadcasts_lock:
            broadcasts = self._queued_broadcasts + self._new_broadcasts
            self._queued_broadcasts = []
            self._new_broadcasts = []
        for broadcast in broadcasts:
            broadcast.finish(error)

        self._bus.discard_all_unsent()
        self._fail_active_request(error)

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
