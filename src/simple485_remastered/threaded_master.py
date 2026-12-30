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
    PreemptedByPriorityRequestException,
    RequestPreemptedException,
)
from .master import DEFAULT_MAX_RETRIES, DEFAULT_RESPONSE_TIMEOUT_MS, Master
from .models import OutgoingMessage, ReceivedMessage, Request, Response
from .protocol import BROADCAST_ADDRESS, LINE_READY_TIME_MS, MAX_MESSAGE_LEN, is_valid_node_address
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

#: A priority request goes out after the line has been idle this long (ms) while another slave owes an
#: answer. A slave that works answers sooner. An answer that meets the priority request on the line
#: destroys both, and the priority request is repeated only after its whole timeout.
ANSWER_GRACE_TIME_MS = 200

#: The longest time (ms) a priority request waits for the active request, also on a noisy line.
MAX_ANSWER_GRACE_TIME_MS = 500

#: How often (s) a caller that waits without a time limit checks that the bus still runs.
_BUS_CHECK_INTERVAL_S = 0.5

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


@dataclass(eq=False)
class _PriorityRequest:
    """A priority request on its way from the calling thread to the slave and back."""

    address: int
    payload: bytes
    timeout_ms: int
    max_retries: int
    received_at: "_Moment"
    received_ms: int = field(default_factory=get_milliseconds)
    request: Request | None = None
    is_waiting_for_line: bool = True
    done: threading.Event = field(default_factory=threading.Event)
    answer: ReceivedMessage | None = None
    elapsed_ms: int | None = None
    error: Exception | None = None
    is_abandoned: bool = False


@dataclass(frozen=True)
class _Moment:
    """How many priority broadcasts and priority requests there have been so far."""

    broadcast_count: int
    request_count: int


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
        _broadcasts_lock (threading.Lock): Guards the lists of new broadcasts and new
            priority requests, and the numbers of both. Never held during I/O, so a
            priority command does not wait for anything.
        _no_priority_requests (threading.Event): Cleared while a priority request is in
            progress. Other commands wait for it.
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
        self._new_priority_requests: list[_PriorityRequest] = []
        self._priority_requests: list[_PriorityRequest] = []
        self._pending_priority_requests = 0
        self._no_priority_requests = threading.Event()
        self._no_priority_requests.set()
        self._priority_request_count = 0
        # The number of the last priority request to each address.
        self._last_priority_request: dict[int, int] = {}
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
            PreemptedByPriorityRequestException: If a priority request took its place.
        """
        self._require_running_bus()

        with self.preemptible_command(), self._request_lock:
            effective_timeout_ms = timeout_ms if timeout_ms is not None else self._request_timeout_ms
            effective_max_retries = max_retries if max_retries is not None else self._max_request_retries

            self._acquire_bus_after_priority_requests()
            try:
                with self._broadcasts_lock:
                    self._require_not_preempted(address)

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

            # No message indicates a timeout handled by _handle_max_retries_exceeded
            return self._build_response(address, self._response_message, self._elapsed_ms, self._number_of_retries)

    def send_priority_request(
        self, address: int, payload: bytes, *, timeout_ms: int | None = None, max_retries: int | None = None
    ) -> Response:
        """Sends a request ahead of the other requests and blocks until it is answered or times out.

        It does not wait for a silent slave: a request in progress that has had
        `ANSWER_GRACE_TIME_MS` without an answer is given up together with its retries and gets a
        `PreemptedByPriorityRequestException`. An answer that comes later is ignored.

        Requests to the same slave and broadcasts that already wait for their turn get the same
        exception, because they would undo the priority request. Requests to other slaves go out
        after it.

        Several priority requests are in progress at the same time, so none of them waits for the
        retries of another one. A priority broadcast goes ahead of them all.

        Args:
            address (int): The destination slave address
            payload (bytes): The data payload to send
            timeout_ms (int, optional): Response timeout for each attempt, from the moment it is sent.
                The master's default is used when omitted.
            max_retries (int, optional): Extra attempts after the first.
                The master's default is used when omitted.

        Returns:
            Response: A `Response` object detailing the outcome of the request.

        Raises:
            ValueError: If the address or the length of the payload is out of range.
            MaxRetriesExceededException: If `raise_on_response_error` is True, and
                the request times out after all retries.
            BusUnavailableException: If the bus is not running, or stops while
                the request is in progress.
            RequestPreemptedException: If a priority broadcast took the place of this request.
        """
        if not is_valid_node_address(address):
            raise ValueError(f"Destination address {address} is out of valid range.")
        if not 0 < len(payload) <= MAX_MESSAGE_LEN:
            raise ValueError(f"The payload must have between 1 and {MAX_MESSAGE_LEN} bytes.")
        self._require_running_bus()

        with self._broadcasts_lock:
            if not self._is_running:
                raise BusUnavailableException("The bus stopped before the request could be sent.")
            self._priority_request_count += 1
            self._last_priority_request[address] = self._priority_request_count
            priority_request = _PriorityRequest(
                address,
                payload,
                timeout_ms=timeout_ms if timeout_ms is not None else self._request_timeout_ms,
                max_retries=max_retries if max_retries is not None else self._max_request_retries,
                received_at=self._now(),
            )
            self._new_priority_requests.append(priority_request)
            self._pending_priority_requests += 1
            self._no_priority_requests.clear()

        try:
            self._wait_while_bus_runs(priority_request.done)
        except BusUnavailableException:
            # If the thread comes back, it drops the request instead of sending it late.
            priority_request.is_abandoned = True
            raise

        if priority_request.error is not None:
            raise priority_request.error
        retry_count = priority_request.request.retry_count if priority_request.request is not None else 0
        return self._build_response(address, priority_request.answer, priority_request.elapsed_ms, retry_count)

    def _build_response(
        self, address: int, message: ReceivedMessage | None, elapsed_ms: int | None, retry_count: int | None
    ) -> Response:
        """Turns the outcome of a request into the result for its caller. No message means no answer."""
        if message is not None:
            return Response(
                success=True,
                length=message.length,
                rtt=elapsed_ms,
                payload=message.payload,
                retry_count=retry_count,
            )

        response = Response(
            success=False,
            failure_reason=f"No response received from address {address} after {retry_count} retries.",
            retry_count=retry_count,
        )
        self._logger.error(response.failure_reason)
        if self._raise_on_response_error:
            raise MaxRetriesExceededException(response)
        return response

    def send_broadcast(
        self,
        payload: bytes,
        *,
        timeout_ms: int = DEFAULT_BROADCAST_TIMEOUT_MS,
        may_follow_priority_request: bool = False,
    ) -> None:
        """Sends a broadcast and blocks until it has left the port.

        Args:
            payload (bytes): The data payload to send
            timeout_ms (int): Time for the broadcast to leave the port, once no priority request is
                in progress
            may_follow_priority_request (bool): Send the broadcast also when a priority request came
                while it was waiting. Only for a message that does not undo what the priority request did.

        Raises:
            BusUnavailableException: If the bus is not running.
            BroadcastNotSentException: If the line was not free in time.
            RequestPreemptedException: If a priority broadcast took the place of this one.
            PreemptedByPriorityRequestException: If a priority request came while this one was waiting.
        """
        with self.preemptible_command():
            self._broadcast(
                payload,
                timeout_ms=timeout_ms,
                is_priority=False,
                may_follow_priority_request=may_follow_priority_request,
            )

    def send_priority_broadcast(
        self, payload: bytes, *, timeout_ms: int = DEFAULT_PRIORITY_BROADCAST_TIMEOUT_MS
    ) -> None:
        """Sends a broadcast ahead of everything else and blocks until it has left the port.

        The active request is given up together with its retries, the output queue is
        emptied, and commands that already wait for their turn are rejected, priority
        requests included. All of them get a `RequestPreemptedException`. Commands sent
        later follow the broadcast.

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
        inside the block. A priority request rejects the requests to its slave and the
        broadcasts, unless they `may_follow_priority_request`. Wrap a wait of your own,
        such as a lock, that comes before `send_request` or `send_broadcast`. A nested
        block keeps the outer moment.
        """
        if getattr(self._command, "received_at", None) is not None:
            yield
            return

        with self._broadcasts_lock:
            self._command.received_at = self._now()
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

    def _now(self) -> _Moment:
        """Called with `_broadcasts_lock` held."""
        return _Moment(self._priority_broadcast_count, self._priority_request_count)

    def _require_not_preempted(self, address: int | None = None) -> None:
        """Called with `_broadcasts_lock` held. A broadcast has no address."""
        self._require_no_newer_priority_broadcast()

        received_at: _Moment = self._command.received_at
        last_request = self._priority_request_count if address is None else self._last_priority_request.get(address, 0)
        if last_request > received_at.request_count:
            raise PreemptedByPriorityRequestException(
                "A priority request came while the command was waiting.", was_sent=False
            )

    def _require_no_newer_priority_broadcast(self) -> None:
        """Called with `_broadcasts_lock` held."""
        if self._command.received_at.broadcast_count != self._priority_broadcast_count:
            raise RequestPreemptedException("A priority broadcast was sent while the command was waiting.")

    def _wait_while_bus_runs(self, event: threading.Event) -> None:
        """Waits for the event as long as the bus runs."""
        while not event.wait(_BUS_CHECK_INTERVAL_S):
            if self.is_bus_running():
                continue
            # When the computer stood still, the caller can wake up before the communications thread.
            if event.wait(_CATCH_UP_TIME_MS / 1000):
                return
            self._require_running_bus()

    def _acquire_bus_after_priority_requests(self) -> None:
        """Takes `_bus_lock` at a moment when no priority request is in progress."""
        while True:
            self._wait_while_bus_runs(self._no_priority_requests)
            self._acquire_bus()
            if self._no_priority_requests.is_set():
                return
            self._bus_lock.release()

    def _acquire_bus(self) -> None:
        """Takes `_bus_lock` unless the bus stops in the meantime."""
        if not self._bus_lock.acquire(timeout=MAX_LOOP_TIME_MS / 1000):
            raise BusUnavailableException("The communications thread is stuck.")
        if not self._is_running:
            self._bus_lock.release()
            raise BusUnavailableException("The bus stopped before the request could be sent.")

    def _broadcast(
        self, payload: bytes, *, timeout_ms: int, is_priority: bool, may_follow_priority_request: bool = False
    ) -> None:
        self._require_running_bus()

        while True:
            if not is_priority:
                self._wait_while_bus_runs(self._no_priority_requests)
            broadcast = _Broadcast(payload, deadline_ms=get_milliseconds() + timeout_ms, is_priority=is_priority)
            with self._broadcasts_lock:
                if not self._is_running:
                    raise BusUnavailableException("The bus stopped before the broadcast could be sent.")
                if is_priority:
                    self._priority_broadcast_count += 1
                else:
                    if may_follow_priority_request:
                        self._require_no_newer_priority_broadcast()
                    else:
                        self._require_not_preempted()
                    if not self._no_priority_requests.is_set():
                        continue
                self._new_broadcasts.append(broadcast)
                break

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
                    self._advance_priority_requests()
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
        """Moves the broadcasts from the calling threads to the output queue.

        Takes over the new priority requests too. Those that came before a priority broadcast are
        given up in its favour.
        """
        with self._broadcasts_lock:
            new_broadcasts, self._new_broadcasts = self._new_broadcasts, []
            new_priority_requests, self._new_priority_requests = self._new_priority_requests, []
            broadcast_count = self._priority_broadcast_count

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

        self._priority_requests += new_priority_requests
        for priority_request in new_priority_requests:
            if priority_request.received_at.broadcast_count != broadcast_count:
                self._give_up_priority_request(priority_request)

    def _advance_priority_requests(self) -> None:
        """Ends the priority requests that ran out of time, and sends the next one when the line allows it."""
        for priority_request in list(self._priority_requests):
            request = priority_request.request
            if priority_request.is_abandoned:
                if request is not None:
                    self._bus.discard_unsent(request.dst_address, request.transaction_id)
                self._finish_priority_request(priority_request)
                continue

            if priority_request.is_waiting_for_line or request is None or not request.is_timed_out():
                continue
            if request.retries_left():
                priority_request.is_waiting_for_line = True
                # The others that wait go first.
                self._priority_requests.remove(priority_request)
                self._priority_requests.append(priority_request)
            else:
                self._bus.discard_unsent(request.dst_address, request.transaction_id)
                self._logger.error(f"Priority request to {request.dst_address} exceeded max retries.")
                self._finish_priority_request(priority_request)

        waiting = next((each for each in self._priority_requests if each.is_waiting_for_line), None)
        if waiting is not None and self._make_way_for(waiting):
            self._send_priority_request(waiting)

    def _make_way_for(self, priority_request: _PriorityRequest) -> bool:
        """Tells whether the priority request can go out now, and gives up the active request if it can."""
        idle_ms = get_milliseconds() - self._bus.get_last_bus_activity()
        is_quiet = idle_ms >= ANSWER_GRACE_TIME_MS

        active_request = self._active_request
        if active_request is not None:
            is_unsent = self._bus.discard_unsent(active_request.dst_address, active_request.transaction_id)
            waited_ms = get_milliseconds() - priority_request.received_ms
            if not is_unsent and not is_quiet and waited_ms < MAX_ANSWER_GRACE_TIME_MS:
                return False
            self._logger.warning(f"Giving up the request to {active_request.dst_address}.")
            self._fail_active_request(
                PreemptedByPriorityRequestException(
                    "A priority request took the place of the request.",
                    was_sent=not is_unsent or active_request.retry_count > 0,
                )
            )
            return True

        return is_quiet or all(each.is_waiting_for_line for each in self._priority_requests)

    def _send_priority_request(self, priority_request: _PriorityRequest) -> None:
        priority_request.is_waiting_for_line = False
        if priority_request.request is not None:
            self._retry_request(priority_request.request)
            return

        priority_request.request = Request(
            dst_address=priority_request.address,
            message_payload=priority_request.payload,
            transaction_id=self._increment_transaction_id(),
            timestamp_sent_ms=get_milliseconds(),
            timeout_ms=priority_request.timeout_ms,
            max_retries=priority_request.max_retries,
            _originating_bus=self._bus,
        )
        self._send_unicast_message(
            priority_request.address, priority_request.payload, priority_request.request.transaction_id
        )

    def _finish_priority_request(self, priority_request: _PriorityRequest, error: Exception | None = None) -> None:
        self._priority_requests.remove(priority_request)
        with self._broadcasts_lock:
            self._pending_priority_requests -= 1
            if self._pending_priority_requests == 0:
                self._no_priority_requests.set()
        priority_request.error = error
        priority_request.done.set()

    def _give_up_priority_request(self, priority_request: _PriorityRequest) -> None:
        self._finish_priority_request(
            priority_request, RequestPreemptedException("A priority broadcast took the place of the request.")
        )

    def _handle_incoming_message(self, message: ReceivedMessage, elapsed_ms: int | None = None) -> None:
        """Matches the message against the priority requests first, then against the active request."""
        for priority_request in self._priority_requests:
            request = priority_request.request
            if (
                request is not None
                and not message.is_broadcast()
                and (message.src_address, message.transaction_id) == (request.dst_address, request.transaction_id)
            ):
                priority_request.answer = message
                priority_request.elapsed_ms = self._bus.get_last_bus_activity() - request.timestamp_sent_ms
                self._finish_priority_request(priority_request)
                return

        super()._handle_incoming_message(message, elapsed_ms)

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
        for priority_request in list(self._priority_requests):
            self._give_up_priority_request(priority_request)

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
            self._priority_requests += self._new_priority_requests
            self._new_priority_requests = []
        for broadcast in broadcasts:
            broadcast.finish(error)
        for priority_request in list(self._priority_requests):
            self._finish_priority_request(priority_request, error)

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
