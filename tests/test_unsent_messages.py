"""A request that was reported as failed must not reach the slave later."""

from __future__ import annotations

import time

import pytest

from src.simple485_remastered import Request
from src.simple485_remastered.utils import get_milliseconds
from tests.test_master_slave import SLAVE_ADDRESS, master  # noqa: F401  (fixture)


@pytest.fixture
def busy_line(master, mocker):  # noqa: F811
    """A line that never clears, and a clock that the test moves."""
    clock = mocker.Mock(return_value=get_milliseconds())
    for module in ("models", "core", "master", "node"):
        mocker.patch(f"src.simple485_remastered.{module}.get_milliseconds", new=clock)
    line = mocker.patch.object(master._bus, "_receive")

    def pass_time(milliseconds: int, *, busy: bool = True) -> None:
        clock.return_value += milliseconds
        line.side_effect = (lambda: setattr(master._bus, "_last_bus_activity", clock.return_value)) if busy else None

    pass_time(0)
    return pass_time


def test_a_retry_replaces_the_copy_that_was_never_sent(master, mock_serial_port, busy_line):  # noqa: F811
    master._send_request(SLAVE_ADDRESS, b"activate", timeout=100, max_retries=3)
    for _ in range(3):
        master._loop()
        busy_line(101)
    master._loop()
    assert mock_serial_port.in_waiting == 0

    busy_line(20, busy=False)
    for _ in range(5):
        master._loop()
        busy_line(20, busy=False)

    assert bytes(mock_serial_port._read_buffer).count(b"\x01" + bytes([SLAVE_ADDRESS, 0])) == 1


def test_a_failed_request_is_never_sent(master, mock_serial_port, busy_line):  # noqa: F811
    master._send_request(SLAVE_ADDRESS, b"activate", timeout=100, max_retries=0)
    master._loop()
    busy_line(101)
    master._loop()
    failed: Request = master._handle_max_retries_exceeded.call_args[0][0]
    assert failed.dst_address == SLAVE_ADDRESS

    busy_line(20, busy=False)
    master._loop()

    assert mock_serial_port.in_waiting == 0
    assert not master._pending_send()


def test_a_correction_of_the_system_clock_does_not_change_the_timeouts(mocker):
    before = get_milliseconds()
    mocker.patch("time.time", return_value=time.time() - 5)

    assert before <= get_milliseconds() <= before + 100
