"""A computer that stands still for a moment is not a failed bus. A thread that ended or hangs is one."""

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from src.simple485_remastered import BusUnavailableException, MaxRetriesExceededException, ThreadedMaster
from tests.conftest import MockSerial

SILENT_SLAVE = 5
REQUEST_TIMEOUT_MS = 300
STANDSTILL_S = 1.25
STANDSTILLS = 5

# Its own process, so that all of it can be stopped, as when the computer has no time for it.
_PROGRAM = f"""
from src.simple485_remastered import ThreadedMaster
from tests.conftest import MockSerial

master = ThreadedMaster(interface=MockSerial(), request_timeout_ms={REQUEST_TIMEOUT_MS}, max_request_retries=0)
master.start()
for _ in range({STANDSTILLS}):
    print("asking", flush=True)
    try:
        master.send_request({SILENT_SLAVE}, b"state")
    except Exception as error:
        print(type(error).__name__, flush=True)
"""


@pytest.fixture
def master() -> Iterator[ThreadedMaster]:
    master = ThreadedMaster(interface=MockSerial(), request_timeout_ms=REQUEST_TIMEOUT_MS, max_request_retries=0)
    master.start()
    yield master
    master.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no signal that stops a process for a while")
def test_silent_slave_during_a_standstill_is_not_a_failed_bus() -> None:
    program = subprocess.Popen(
        [sys.executable, "-c", _PROGRAM], cwd=Path(__file__).parents[1], stdout=subprocess.PIPE, text=True
    )
    assert program.stdout is not None
    outcomes = []
    try:
        for _ in range(STANDSTILLS):
            assert program.stdout.readline() == "asking\n"
            time.sleep(REQUEST_TIMEOUT_MS / 1000 / 2)
            os.kill(program.pid, signal.SIGSTOP)
            time.sleep(STANDSTILL_S)
            os.kill(program.pid, signal.SIGCONT)
            outcomes.append(program.stdout.readline().strip())
    finally:
        program.kill()
        program.wait()
        program.stdout.close()

    assert outcomes == [MaxRetriesExceededException.__name__] * STANDSTILLS


def test_thread_that_hangs_is_reported_in_time(master: ThreadedMaster, monkeypatch: pytest.MonkeyPatch) -> None:
    released = threading.Event()
    monkeypatch.setattr(master, "_loop", lambda: released.wait(10))

    started = time.monotonic()
    with pytest.raises(BusUnavailableException, match="did not report"):
        master.send_request(SILENT_SLAVE, b"state")
    took_s = time.monotonic() - started
    released.set()

    # The timeout of the request, the time for the report and the time to catch up.
    assert took_s < REQUEST_TIMEOUT_MS / 1000 + 0.5 + 0.5 + 0.1


def test_thread_that_ends_is_reported_at_once(master: ThreadedMaster, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> None:
        raise OSError("The port is gone.")

    monkeypatch.setattr(master, "_loop", fail)

    started = time.monotonic()
    with pytest.raises(BusUnavailableException):
        master.send_request(SILENT_SLAVE, b"state")
    assert time.monotonic() - started < 0.1


def test_priority_broadcast_does_not_wait_longer_for_a_thread_that_hangs(
    master: ThreadedMaster, monkeypatch: pytest.MonkeyPatch
) -> None:
    released = threading.Event()
    monkeypatch.setattr(master, "_loop", lambda: released.wait(10))

    started = time.monotonic()
    with pytest.raises(BusUnavailableException):
        master.send_priority_broadcast(b"stop", timeout_ms=200)
    took_s = time.monotonic() - started
    released.set()

    assert took_s < 0.2 + 0.5 + 0.1
