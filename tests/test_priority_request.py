"""A priority request, such as the stop of one device, must not wait for a silent slave."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import pytest
import serial

from src.simple485_remastered import (
    BusUnavailableException,
    MaxRetriesExceededException,
    PreemptedByPriorityRequestException,
    RequestPreemptedException,
    ThreadedMaster,
)
from src.simple485_remastered.protocol import BROADCAST_ADDRESS
from src.simple485_remastered.threaded_master import ANSWER_GRACE_TIME_MS, MAX_ANSWER_GRACE_TIME_MS
from tests.test_priority_broadcast import STOP, Call, Wire, _keep_line_busy, decode, packet, wait_until

SILENT = 5
OTHER_SILENT = 6
ALIVE = 7


class Bus:
    """The slaves on the far end of the wire. ALIVE answers everything, the others nothing."""

    def __init__(self, wire: Wire) -> None:
        self._wire = wire
        self.answer_delay_s = 0.0
        #: Every packet that has left the master: (time, address, transaction ID, payload)
        self.heard: list[tuple[float, int, int, bytes]] = []
        wire.on_write = self._hear

    def _hear(self, sent: bytes) -> None:
        for address in (SILENT, OTHER_SILENT, ALIVE):
            for message in decode(sent, address=address):
                if message.is_broadcast() and address != ALIVE:
                    continue  # Every slave hears a broadcast, one record is enough
                self.heard.append((time.monotonic(), message.dest_address, message.transaction_id, message.payload))
                if message.dest_address == ALIVE:
                    threading.Timer(self.answer_delay_s, self.answer, (ALIVE, message.transaction_id)).start()

    def answer(self, address: int, transaction_id: int, payload: bytes = b"ok") -> None:
        self._wire.incoming += packet(address, 0, payload, transaction_id)

    def order(self) -> list[tuple[int, bytes]]:
        return [(address, payload) for _, address, _, payload in self.heard]

    def is_sent(self, address: int, payload: bytes) -> bool:
        return (address, payload) in self.order()


@pytest.fixture
def wire() -> Wire:
    return Wire()


@pytest.fixture
def bus(wire: Wire) -> Bus:
    return Bus(wire)


@pytest.fixture
def master(wire: Wire, bus: Bus) -> Iterator[ThreadedMaster]:
    threaded_master = ThreadedMaster(interface=wire, request_timeout_ms=5000)  # type: ignore[arg-type]
    threaded_master.start()
    yield threaded_master
    wire.write_gate.set()
    threaded_master.stop()


def _start_request(master: ThreadedMaster, bus: Bus, address: int, payload: bytes) -> Call:
    request = Call(lambda: master.send_request(address, payload))
    wait_until(lambda: bus.is_sent(address, payload))
    return request


def test_it_does_not_wait_for_a_silent_slave(master: ThreadedMaster, bus: Bus) -> None:
    active = _start_request(master, bus, SILENT, b"activate")

    started = time.monotonic()
    response = master.send_priority_request(ALIVE, STOP)

    assert (response.success, response.payload, response.retry_count) == (True, b"ok", 0)
    assert time.monotonic() - started < 0.5
    error = active.outcome()
    assert isinstance(error, PreemptedByPriorityRequestException)
    assert error.was_sent
    assert not isinstance(error, MaxRetriesExceededException)


def test_a_slave_that_is_just_answering_may_finish(master: ThreadedMaster, bus: Bus) -> None:
    """The answer and the priority request would destroy each other on the line."""
    bus.answer_delay_s = 0.1
    active = _start_request(master, bus, ALIVE, b"state")

    assert master.send_priority_request(ALIVE, STOP).success

    assert active.outcome() is None
    assert bus.order() == [(ALIVE, b"state"), (ALIVE, STOP)]


def test_it_goes_out_at_once_on_a_quiet_line(master: ThreadedMaster, bus: Bus) -> None:
    _start_request(master, bus, SILENT, b"activate")
    time.sleep(ANSWER_GRACE_TIME_MS / 1000)

    started = time.monotonic()
    master.send_priority_request(ALIVE, STOP)

    assert time.monotonic() - started < 0.1


def test_a_noisy_line_does_not_hold_it_forever(master: ThreadedMaster, wire: Wire, bus: Bus) -> None:
    active = _start_request(master, bus, SILENT, b"activate")
    is_quiet = threading.Event()

    def make_noise() -> None:
        while not is_quiet.wait(0.05):
            wire.incoming += b"\xff"

    threading.Thread(target=make_noise, daemon=True).start()
    try:
        started = time.monotonic()
        stop = Call(lambda: master.send_priority_request(ALIVE, STOP))
        wait_until(lambda: bus.is_sent(ALIVE, STOP), timeout=2)
        assert time.monotonic() - started < MAX_ANSWER_GRACE_TIME_MS / 1000 + 0.2
    finally:
        is_quiet.set()
    assert isinstance(active.outcome(), PreemptedByPriorityRequestException)
    stop.outcome()


def test_a_late_answer_to_the_preempted_request_does_not_confirm_it(master: ThreadedMaster, bus: Bus) -> None:
    """Also when both requests went to the same slave."""
    active = _start_request(master, bus, SILENT, b"activate")
    stop = Call(lambda: master.send_priority_request(SILENT, STOP, timeout_ms=300, max_retries=0))
    wait_until(lambda: bus.is_sent(SILENT, STOP))

    bus.answer(SILENT, bus.heard[0][2])

    assert isinstance(active.outcome(), PreemptedByPriorityRequestException)
    assert isinstance(stop.outcome(), MaxRetriesExceededException)


def test_it_is_repeated_with_the_budget_of_the_caller(master: ThreadedMaster, bus: Bus) -> None:
    started = time.monotonic()
    with pytest.raises(MaxRetriesExceededException) as error:
        master.send_priority_request(SILENT, STOP, timeout_ms=100, max_retries=2)

    assert 0.3 <= time.monotonic() - started < 0.6
    assert error.value.response.retry_count == 2
    assert bus.order() == [(SILENT, STOP)] * 3
    assert len({transaction_id for _, _, transaction_id, _ in bus.heard}) == 3


def test_an_answer_to_a_repeat_confirms_it(master: ThreadedMaster, bus: Bus) -> None:
    results = []
    stop = Call(lambda: results.append(master.send_priority_request(SILENT, STOP, timeout_ms=100, max_retries=3)))
    wait_until(lambda: len(bus.heard) == 2)
    bus.answer(SILENT, bus.heard[1][2])

    assert stop.outcome() is None
    assert (results[0].success, results[0].retry_count) == (True, 1)


def test_two_at_once_both_arrive_and_do_not_wait_for_each_other(master: ThreadedMaster, bus: Bus) -> None:
    active = _start_request(master, bus, OTHER_SILENT, b"activate")
    first = Call(lambda: master.send_priority_request(SILENT, STOP, timeout_ms=1000, max_retries=0))
    time.sleep(0.02)

    started = time.monotonic()
    assert master.send_priority_request(ALIVE, STOP).success

    assert time.monotonic() - started < 0.7
    assert isinstance(active.outcome(), PreemptedByPriorityRequestException)
    # The first one keeps its whole time.
    assert first.is_alive()
    assert isinstance(first.outcome(2), MaxRetriesExceededException)
    assert bus.order()[1:] == [(SILENT, STOP), (ALIVE, STOP)]


def test_two_to_the_same_slave_are_both_confirmed(master: ThreadedMaster, bus: Bus) -> None:
    calls = [Call(lambda: master.send_priority_request(ALIVE, STOP)) for _ in range(2)]

    assert [call.outcome() for call in calls] == [None, None]


def test_waiting_commands_that_would_undo_it_are_rejected(master: ThreadedMaster, bus: Bus) -> None:
    active = _start_request(master, bus, SILENT, b"activate")
    lock = threading.Lock()
    lock.acquire()

    def behind_a_lock_of_the_caller(send) -> None:
        with master.preemptible_command(), lock:
            send()

    same_slave = Call(lambda: master.send_request(ALIVE, b"reset"))
    same_slave_behind_a_lock = Call(lambda: behind_a_lock_of_the_caller(lambda: master.send_request(ALIVE, b"reset")))
    broadcast = Call(lambda: behind_a_lock_of_the_caller(lambda: master.send_broadcast(b"reset")))
    harmless_broadcast = Call(
        lambda: behind_a_lock_of_the_caller(lambda: master.send_broadcast(b"time", may_follow_priority_request=True))
    )
    other_slave = Call(
        lambda: behind_a_lock_of_the_caller(lambda: master.send_request(SILENT, b"state", timeout_ms=50, max_retries=0))
    )
    time.sleep(0.05)

    assert master.send_priority_request(ALIVE, STOP).success
    lock.release()

    assert isinstance(active.outcome(), PreemptedByPriorityRequestException)
    for call in (same_slave, same_slave_behind_a_lock, broadcast):
        error = call.outcome()
        assert isinstance(error, PreemptedByPriorityRequestException)
        assert not error.was_sent
    assert harmless_broadcast.outcome() is None
    assert isinstance(other_slave.outcome(), MaxRetriesExceededException)
    assert (ALIVE, b"reset") not in bus.order()
    assert (BROADCAST_ADDRESS, b"reset") not in bus.order()


def test_later_commands_wait_until_it_is_over(master: ThreadedMaster, bus: Bus) -> None:
    stop = Call(lambda: master.send_priority_request(SILENT, STOP, timeout_ms=200, max_retries=1))
    wait_until(lambda: bus.is_sent(SILENT, STOP))
    later = [Call(lambda: master.send_request(ALIVE, b"state")), Call(lambda: master.send_broadcast(b"reset"))]

    assert isinstance(stop.outcome(), MaxRetriesExceededException)
    assert [call.outcome() for call in later] == [None, None]
    assert bus.order()[:2] == [(SILENT, STOP), (SILENT, STOP)]
    assert sorted(bus.order()[2:]) == [(ALIVE, b"state"), (BROADCAST_ADDRESS, b"reset")]


def test_a_priority_broadcast_goes_ahead_of_it(master: ThreadedMaster, bus: Bus) -> None:
    active = _start_request(master, bus, OTHER_SILENT, b"activate")
    waiting = Call(lambda: master.send_priority_request(ALIVE, STOP))
    in_progress = Call(lambda: master.send_priority_request(SILENT, STOP))
    time.sleep(0.02)

    started = time.monotonic()
    master.send_priority_broadcast(b"all")

    assert time.monotonic() - started < 0.3
    for call in (active, waiting, in_progress):
        error = call.outcome()
        assert isinstance(error, RequestPreemptedException)
        assert not isinstance(error, PreemptedByPriorityRequestException)
    assert bus.order() == [(OTHER_SILENT, b"activate"), *[(BROADCAST_ADDRESS, b"all")] * 3]


def test_a_priority_broadcast_ends_one_that_waits_for_its_answer(master: ThreadedMaster, bus: Bus) -> None:
    in_progress = Call(lambda: master.send_priority_request(SILENT, STOP))
    wait_until(lambda: bus.is_sent(SILENT, STOP))

    master.send_priority_broadcast(b"all")

    assert type(in_progress.outcome()) is RequestPreemptedException
    assert bus.order()[1:] == [(BROADCAST_ADDRESS, b"all")] * 3


def test_it_follows_a_priority_broadcast_that_came_first(master: ThreadedMaster, wire: Wire, bus: Bus) -> None:
    is_quiet = _keep_line_busy(wire)
    time.sleep(0.02)
    broadcast = Call(lambda: master.send_priority_broadcast(b"all"))
    time.sleep(0.02)
    stop = Call(lambda: master.send_priority_request(ALIVE, STOP))
    time.sleep(0.02)
    is_quiet.set()

    assert broadcast.outcome() is None
    assert stop.outcome() is None
    assert bus.order() == [*[(BROADCAST_ADDRESS, b"all")] * 3, (ALIVE, STOP)]


def test_a_request_that_has_not_left_the_port_never_does(master: ThreadedMaster, wire: Wire, bus: Bus) -> None:
    is_quiet = _keep_line_busy(wire)
    time.sleep(0.02)
    unsent = Call(lambda: master.send_request(SILENT, b"activate"))
    time.sleep(0.05)
    stop = Call(lambda: master.send_priority_request(ALIVE, STOP))

    error = unsent.outcome()
    assert isinstance(error, PreemptedByPriorityRequestException)
    assert not error.was_sent
    is_quiet.set()
    assert stop.outcome() is None
    assert bus.order() == [(ALIVE, STOP)]


def test_a_dead_bus_ends_it(master: ThreadedMaster, wire: Wire, bus: Bus) -> None:
    stop = Call(lambda: master.send_priority_request(SILENT, STOP))
    wait_until(lambda: bus.is_sent(SILENT, STOP))
    waiting = Call(lambda: master.send_request(ALIVE, b"state"))
    time.sleep(0.05)

    wire.read_error = serial.SerialException("device disconnected")

    assert isinstance(stop.outcome(), BusUnavailableException)
    assert isinstance(waiting.outcome(2), BusUnavailableException)
    with pytest.raises(BusUnavailableException):
        master.send_priority_request(SILENT, STOP)


def test_a_stuck_bus_is_reported_and_sends_nothing_late(
    master: ThreadedMaster, wire: Wire, bus: Bus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.simple485_remastered.threaded_master.MAX_LOOP_TIME_MS", 200)
    wire.write_gate.clear()
    first = Call(lambda: master.send_broadcast(b"first", timeout_ms=200))
    time.sleep(0.05)

    with pytest.raises(BusUnavailableException):
        master.send_priority_request(ALIVE, STOP)
    first.outcome()

    wire.write_gate.set()
    wait_until(master.is_bus_running)
    assert master.send_request(ALIVE, b"state").success
    assert (ALIVE, STOP) not in bus.order()


def test_nothing_is_sent_after_the_caller_has_given_up(
    master: ThreadedMaster, wire: Wire, bus: Bus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The packet waits for a free line when the caller learns that the bus does not work."""
    is_quiet = _keep_line_busy(wire)
    time.sleep(0.02)

    def give_up(_event: threading.Event) -> None:
        wait_until(master._bus.pending_send)
        raise BusUnavailableException("stuck")

    monkeypatch.setattr(master, "_wait_while_bus_runs", give_up)
    with pytest.raises(BusUnavailableException):
        master.send_priority_request(ALIVE, STOP)
    monkeypatch.undo()
    is_quiet.set()

    assert master.send_request(ALIVE, b"state").success
    assert bus.order() == [(ALIVE, b"state")]


@pytest.mark.parametrize(("address", "payload"), [(BROADCAST_ADDRESS, STOP), (ALIVE, b""), (ALIVE, bytes(256))])
def test_a_wrong_address_or_payload_is_refused_at_once(master: ThreadedMaster, address: int, payload: bytes) -> None:
    with pytest.raises(ValueError):
        master.send_priority_request(address, payload)
    assert master._no_priority_requests.is_set()
