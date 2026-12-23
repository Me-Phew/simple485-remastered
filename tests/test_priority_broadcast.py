"""An emergency stop must reach every slave at once, whatever the bus is doing."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

import pytest
import serial

from src.simple485_remastered import (
    BroadcastNotSentException,
    BusUnavailableException,
    ReceivedMessage,
    RequestPreemptedException,
    ThreadedMaster,
)
from src.simple485_remastered.core import Simple485Remastered
from src.simple485_remastered.protocol import BROADCAST_ADDRESS
from src.simple485_remastered.threaded_master import MAX_FAILED_WRITES

SLAVE_ADDRESS = 5
STOP = b"\x13"


class Wire:
    """The master's port. Records every packet it sends and holds what it is to receive."""

    def __init__(self) -> None:
        self.is_open = True
        self.baudrate = 1_000_000
        self.sent: list[bytes] = []
        self.incoming = bytearray()
        self.read_error: Exception | None = None
        self.write_error: Exception | None = None
        self.write_gate = threading.Event()
        self.write_gate.set()
        self.on_write: Callable[[bytes], None] = lambda _packet: None

    @property
    def in_waiting(self) -> int:
        if self.read_error is not None:
            raise self.read_error
        return len(self.incoming)

    def read(self, size: int = 1) -> bytes:
        data = bytes(self.incoming[:size])
        del self.incoming[:size]
        return data

    def write(self, packet: bytes) -> int:
        self.write_gate.wait()
        if self.write_error is not None:
            raise self.write_error
        self.sent.append(packet)
        self.on_write(packet)
        return len(packet)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False

    def payloads(self) -> list[bytes]:
        return [message.payload for message in decode(b"".join(self.sent))]


def packet(src: int, dst: int, payload: bytes, transaction_id: int = 0) -> bytes:
    bus = Simple485Remastered(interface=Wire(), address=src)  # type: ignore[arg-type]
    return bus.queue_message(dst, payload, transaction_id).buffer


def decode(data: bytes, *, address: int = SLAVE_ADDRESS) -> list[ReceivedMessage]:
    """What the slave at the address makes of the bytes on the line."""
    bus = Simple485Remastered(interface=Wire(), address=address)  # type: ignore[arg-type]
    for byte in data:
        bus._process_byte(bytes([byte]))
    return [bus.read() for _ in range(bus.available())]


class Call(threading.Thread):
    """Runs a blocking call of the master and keeps its outcome."""

    def __init__(self, function: Callable[[], object]) -> None:
        super().__init__(daemon=True)
        self._function = function
        self.error: BaseException | None = None
        self.start()

    def run(self) -> None:
        try:
            self._function()
        except Exception as e:
            self.error = e

    def outcome(self, timeout: float = 1.0) -> BaseException | None:
        self.join(timeout)
        assert not self.is_alive(), "the call is still blocked"
        return self.error


def wait_until(condition: Callable[[], bool], timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "the condition was not met in time"
        time.sleep(0.001)


@pytest.fixture
def wire() -> Wire:
    return Wire()


@pytest.fixture
def master(wire: Wire) -> Iterator[ThreadedMaster]:
    threaded_master = ThreadedMaster(interface=wire, request_timeout_ms=5000)  # type: ignore[arg-type]
    threaded_master.start()
    yield threaded_master
    wire.write_gate.set()
    threaded_master.stop()


def test_broadcast_returns_after_the_packet_has_left_the_port(master: ThreadedMaster, wire: Wire) -> None:
    master.send_broadcast(b"\x07")

    assert wire.payloads() == [b"\x07"]


def test_priority_broadcast_does_not_wait_for_a_silent_slave(master: ThreadedMaster, wire: Wire) -> None:
    request = Call(lambda: master.send_request(SLAVE_ADDRESS, b"activate"))
    wait_until(lambda: wire.payloads() == [b"activate"])

    started = time.monotonic()
    master.send_priority_broadcast(STOP)

    assert time.monotonic() - started < 0.5
    assert isinstance(request.outcome(), RequestPreemptedException)
    assert wire.payloads() == [b"activate", STOP, STOP, STOP]


def test_priority_broadcast_rejects_the_commands_that_wait_for_their_turn(master: ThreadedMaster, wire: Wire) -> None:
    active = Call(lambda: master.send_request(SLAVE_ADDRESS, b"first"))
    wait_until(lambda: wire.payloads() == [b"first"])
    lock = threading.Lock()
    lock.acquire()

    def command_behind_a_lock_of_the_caller(send: Callable[[], object]) -> None:
        with master.preemptible_command(), lock:
            send()

    waiting = [
        Call(lambda: master.send_request(SLAVE_ADDRESS, b"second")),
        Call(lambda: command_behind_a_lock_of_the_caller(lambda: master.send_request(SLAVE_ADDRESS, b"third"))),
        Call(lambda: command_behind_a_lock_of_the_caller(lambda: master.send_broadcast(b"reset"))),
    ]
    time.sleep(0.05)

    master.send_priority_broadcast(STOP)
    lock.release()

    assert [type(call.outcome()) for call in [active, *waiting]] == [RequestPreemptedException] * 4
    time.sleep(0.05)
    assert wire.payloads() == [b"first", STOP, STOP, STOP]


def test_priority_broadcast_empties_the_queue(master: ThreadedMaster, wire: Wire) -> None:
    wire.write_gate.clear()
    first = Call(lambda: master.send_broadcast(b"first"))
    time.sleep(0.05)
    second = Call(lambda: master.send_broadcast(b"second"))
    time.sleep(0.05)
    stop = Call(lambda: master.send_priority_broadcast(STOP))
    time.sleep(0.05)
    wire.write_gate.set()

    assert first.outcome() is None
    assert isinstance(second.outcome(), RequestPreemptedException)
    assert stop.outcome() is None
    assert wire.payloads() == [b"first", STOP, STOP, STOP]


def test_commands_work_again_after_a_priority_broadcast(master: ThreadedMaster, wire: Wire) -> None:
    master.send_priority_broadcast(STOP)
    master.send_priority_broadcast(STOP)

    def answer(sent: bytes) -> None:
        message = decode(sent)[0]
        if message.payload == b"state":
            wire.incoming += packet(SLAVE_ADDRESS, 0, b"idle", message.transaction_id)

    wire.on_write = answer
    assert master.send_request(SLAVE_ADDRESS, b"state").payload == b"idle"


def test_late_answer_of_the_preempted_request_is_not_taken_for_the_next_one(master: ThreadedMaster, wire: Wire) -> None:
    transaction_ids: list[int] = []

    def answer(sent: bytes) -> None:
        message = decode(sent)[0]
        if message.payload == b"old":
            transaction_ids.append(message.transaction_id)
        elif message.payload == b"new":
            wire.incoming += packet(SLAVE_ADDRESS, 0, b"answer to old", transaction_ids[0])
            wire.incoming += packet(SLAVE_ADDRESS, 0, b"answer to new", message.transaction_id)

    wire.on_write = answer
    preempted = Call(lambda: master.send_request(SLAVE_ADDRESS, b"old"))
    wait_until(lambda: bool(transaction_ids))
    master.send_priority_broadcast(STOP)
    assert isinstance(preempted.outcome(), RequestPreemptedException)

    assert master.send_request(SLAVE_ADDRESS, b"new").payload == b"answer to new"


def test_copies_wait_until_a_late_answer_is_over(master: ThreadedMaster, wire: Wire) -> None:
    """The answer starts right after the first copy and takes 100 ms. No copy may fall into it."""
    answer = packet(SLAVE_ADDRESS, 0, b"late", 1)
    answer_times: list[float] = []
    copy_times: list[float] = []

    def send_answer() -> None:
        for byte in answer:
            answer_times.append(time.monotonic())
            wire.incoming.append(byte)
            time.sleep(0.1 / len(answer))

    def on_write(_sent: bytes) -> None:
        copy_times.append(time.monotonic())
        if len(copy_times) == 1:
            threading.Thread(target=send_answer, daemon=True).start()

    wire.on_write = on_write
    master.send_priority_broadcast(STOP)

    assert len(copy_times) == 3
    assert copy_times[1] > answer_times[-1]


@pytest.mark.parametrize("answer", [b"\xc8", bytes(range(1, 30)), b'{"year": 2026, "month": 1, "day": 1}'])
def test_a_collision_with_a_late_answer_does_not_drown_the_broadcast(answer: bytes) -> None:
    """Wherever the answer hits the first copy, every slave still gets the broadcast."""
    copy = packet(0, BROADCAST_ADDRESS, STOP)
    late = packet(SLAVE_ADDRESS, 0, answer, 200)

    for offset in range(-len(late) + 1, len(copy)):
        start = min(0, offset)
        end = max(len(copy), offset + len(late))
        for combine in (int.__and__, int.__or__, int.__xor__):
            line = bytearray()
            for position in range(start, end):
                on_copy = copy[position] if 0 <= position < len(copy) else None
                on_late = late[position - offset] if 0 <= position - offset < len(late) else None
                if on_copy is not None and on_late is not None:
                    line.append(combine(on_copy, on_late))
                else:
                    line.append(on_copy if on_copy is not None else on_late or 0)

            received = decode(bytes(line) + copy + copy, address=9)
            assert STOP in [message.payload for message in received], (offset, combine)


def test_a_receiver_left_in_any_state_gets_the_broadcast_by_the_third_copy() -> None:
    copy = packet(0, BROADCAST_ADDRESS, STOP)
    for payload in (b"\xc8", bytes(range(1, 30))):
        cut = packet(SLAVE_ADDRESS, 0, payload, 1)
        for length in range(len(cut) + 1):
            received = decode(cut[:length] + copy + copy, address=9)
            assert STOP in [message.payload for message in received], length


def _keep_line_busy(wire: Wire) -> threading.Event:
    """Feeds the port with noise until the returned event is set."""
    is_quiet = threading.Event()

    def make_noise() -> None:
        while not is_quiet.wait(0.001):
            wire.incoming += b"\xff"

    threading.Thread(target=make_noise, daemon=True).start()
    return is_quiet


def test_broadcast_is_dropped_when_the_line_never_clears(master: ThreadedMaster, wire: Wire) -> None:
    is_quiet = _keep_line_busy(wire)
    time.sleep(0.02)
    try:
        with pytest.raises(BroadcastNotSentException):
            master.send_priority_broadcast(STOP, timeout_ms=100)
    finally:
        is_quiet.set()

    time.sleep(0.1)
    assert wire.sent == []


def test_two_stops_before_the_first_copy_share_one_broadcast(master: ThreadedMaster, wire: Wire) -> None:
    is_quiet = _keep_line_busy(wire)
    time.sleep(0.02)
    first = Call(lambda: master.send_priority_broadcast(STOP))
    time.sleep(0.02)
    command = Call(lambda: master.send_broadcast(b"reset"))
    time.sleep(0.02)
    second = Call(lambda: master.send_priority_broadcast(STOP))
    time.sleep(0.02)
    assert wire.sent == []
    is_quiet.set()

    assert first.outcome() is None
    assert second.outcome() is None
    assert isinstance(command.outcome(), RequestPreemptedException)
    assert wire.payloads() == [STOP, STOP, STOP]


def test_second_stop_is_sent_after_the_first_ran_out_of_time(master: ThreadedMaster, wire: Wire) -> None:
    is_quiet = _keep_line_busy(wire)
    time.sleep(0.02)
    first = Call(lambda: master.send_priority_broadcast(STOP, timeout_ms=100))
    time.sleep(0.02)
    second = Call(lambda: master.send_priority_broadcast(STOP, timeout_ms=1000))

    assert isinstance(first.outcome(), BroadcastNotSentException)
    is_quiet.set()

    assert second.outcome() is None
    assert wire.payloads() == [STOP, STOP, STOP]


def test_single_failed_writes_are_repeated(master: ThreadedMaster, wire: Wire) -> None:
    errors = [serial.SerialTimeoutException("Write timeout")] * (MAX_FAILED_WRITES - 1)

    def fail(_packet: bytes) -> None:
        if errors:
            wire.sent.pop()
            raise errors.pop()

    wire.on_write = fail
    for _ in range(2):
        master.send_broadcast(b"reset")
        errors += [serial.SerialTimeoutException("Write timeout")] * (MAX_FAILED_WRITES - 1)

    assert wire.payloads() == [b"reset", b"reset"]
    assert master.is_bus_running()


def test_short_fault_of_the_port_does_not_end_the_bus(master: ThreadedMaster, wire: Wire) -> None:
    wire.write_error = serial.SerialException("adapter fault")
    broadcast = Call(lambda: master.send_priority_broadcast(STOP))
    time.sleep(0.5)
    wire.write_error = None

    assert broadcast.outcome() is None
    assert wire.payloads() == [STOP, STOP, STOP]
    assert master.is_bus_running()


def test_port_that_only_reads_is_a_dead_bus(master: ThreadedMaster, wire: Wire) -> None:
    wire.write_error = serial.SerialTimeoutException("Write timeout")

    with pytest.raises(BusUnavailableException):
        master.send_priority_broadcast(STOP)

    wait_until(lambda: not master.is_bus_running())
    assert wire.sent == []


def test_dead_bus_is_reported_at_once(master: ThreadedMaster, wire: Wire) -> None:
    assert master.is_bus_running()
    request = Call(lambda: master.send_request(SLAVE_ADDRESS, b"activate"))
    wait_until(lambda: wire.payloads() == [b"activate"])

    wire.read_error = serial.SerialException("device disconnected")

    assert isinstance(request.outcome(), BusUnavailableException)
    wait_until(lambda: not master.is_bus_running())
    for send in (
        lambda: master.send_request(SLAVE_ADDRESS, b"activate"),
        lambda: master.send_broadcast(b"reset"),
        lambda: master.send_priority_broadcast(STOP),
    ):
        started = time.monotonic()
        with pytest.raises(BusUnavailableException):
            send()
        assert time.monotonic() - started < 0.1


def test_stuck_bus_is_reported_and_sends_nothing_late(
    master: ThreadedMaster, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.simple485_remastered.threaded_master.MAX_LOOP_TIME_MS", 200)
    wire.write_gate.clear()
    first = Call(lambda: master.send_broadcast(b"first", timeout_ms=200))
    time.sleep(0.05)

    with pytest.raises(BusUnavailableException):
        master.send_priority_broadcast(STOP, timeout_ms=10)
    assert isinstance(first.outcome(), BusUnavailableException)
    assert not master.is_bus_running()

    wire.write_gate.set()
    wait_until(master.is_bus_running)
    time.sleep(0.1)
    assert wire.payloads() == [b"first"]


def test_stop_releases_a_waiting_request(master: ThreadedMaster, wire: Wire) -> None:
    request = Call(lambda: master.send_request(SLAVE_ADDRESS, b"activate"))
    wait_until(lambda: wire.payloads() == [b"activate"])

    master.stop()

    assert isinstance(request.outcome(), BusUnavailableException)
