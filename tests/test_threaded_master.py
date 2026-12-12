"""Unit tests for the `ThreadedMaster` class.

These tests focus on the synchronous, blocking behavior of the `ThreadedMaster`
and its interaction with its background I/O thread.
"""

import threading
import time

import pytest

from src.simple485_remastered import MaxRetriesExceededException, ThreadedMaster
from src.simple485_remastered.core import Simple485Remastered
from tests.test_master_slave import SLAVE_ADDRESS, EchoSlave  # Reuse our EchoSlave


@pytest.fixture
def threaded_master(mock_serial_port):
    """Provides a 'live' `ThreadedMaster` instance.

    It yields the master instance that continues to run for the duration of the test.
    """
    # Configure the master to raise exceptions on timeout for most tests.
    master = ThreadedMaster(interface=mock_serial_port, raise_on_response_error=True, request_timeout_ms=10)
    master.start()

    yield master


@pytest.fixture
def threaded_master_no_exceptions(mock_serial_port):
    """Provides a 'live' `ThreadedMaster` instance.

    It yields the master instance that continues to run for the duration of the test.
    """
    # Configure the master to raise exceptions on timeout for most tests.
    master = ThreadedMaster(interface=mock_serial_port, raise_on_response_error=False, request_timeout_ms=10)
    master.start()

    yield master


@pytest.fixture
def slave(mock_serial_port):
    """Provides a responsive `EchoSlave` instance for success-case tests."""
    return EchoSlave(interface=mock_serial_port, address=SLAVE_ADDRESS)


def test_threaded_master_timeout_exception(threaded_master):
    """Verifies that `MaxRetriesExceededException` is raised when no response is received.

    This is achieved by instantiating a master but never running a slave's loop,
    ensuring the master's requests go unanswered.
    """
    # Arrange
    request_payload = b"I will time out"

    # Act & Assert
    # Use pytest.raises to confirm that the expected exception is thrown.
    with pytest.raises(MaxRetriesExceededException) as exc_info:
        # This blocking call will eventually time out because no slave is responding.
        threaded_master.send_request(SLAVE_ADDRESS, request_payload)

    # Assertions on the content of the exception itself.
    assert exc_info.value.response.success is False
    assert "No response received" in exc_info.value.response.failure_reason
    assert exc_info.value.response.retry_count == threaded_master._max_request_retries


def test_threaded_master_no_raise_on_error(threaded_master_no_exceptions):
    """Tests the behavior when `raise_on_response_error` is set to `False`.

    In this mode, a timeout should not raise an exception, but instead return a
    `Response` object with `success=False`.
    """
    # Act: Call the blocking method. No slave is running, so this will time out.
    response = threaded_master_no_exceptions.send_request(SLAVE_ADDRESS, b"timeout payload")

    # Assert: Check the returned Response object for failure details.
    assert response.success is False
    assert response.payload is None
    assert "No response received" in response.failure_reason


def test_send_request_uses_the_per_call_retry_budget(threaded_master):
    """A health probe can ask for one short attempt without changing the master's default."""
    seen: dict[str, int | None] = {}
    original = threaded_master._send_request

    def capture(dst_address, payload, timeout=None, max_retries=None):
        seen["timeout"] = timeout
        seen["max_retries"] = max_retries
        return original(dst_address, payload, timeout=timeout, max_retries=max_retries)

    threaded_master._send_request = capture
    with pytest.raises(MaxRetriesExceededException) as exc_info:
        threaded_master.send_request(SLAVE_ADDRESS, b"probe", timeout_ms=10, max_retries=0)

    assert seen == {"timeout": 10, "max_retries": 0}
    assert exc_info.value.response.retry_count == 0


def test_stop_releases_the_gpio_pin_once(mock_serial_port, mock_lgpio):
    """The communications thread closes the bus, so stop() must not free the same GPIO handle again."""
    master = ThreadedMaster(interface=mock_serial_port, transmit_mode_pin=17, request_timeout_ms=10)
    master.start()
    communications_thread = master._communications_thread

    master.stop()

    assert not communications_thread.is_alive()
    assert not master.is_open()
    assert not mock_serial_port.is_open
    assert mock_lgpio.gpio_free.call_count == 1
    assert mock_lgpio.gpiochip_close.call_count == 1


def test_concurrent_close_releases_the_gpio_pin_once(mock_serial_port, mock_lgpio):
    """Two threads closing the bus at the same time release the GPIO handle only once."""
    bus = Simple485Remastered(interface=mock_serial_port, address=SLAVE_ADDRESS, transmit_mode_pin=17)
    bus.open()
    # Hold the first close() inside gpio_free long enough for the second one to overlap it.
    mock_lgpio.gpio_free.side_effect = lambda *_args: time.sleep(0.05)

    threads = [threading.Thread(target=bus.close) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert mock_lgpio.gpio_free.call_count == 1
    assert mock_lgpio.gpiochip_close.call_count == 1
