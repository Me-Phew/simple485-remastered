"""A collection of low-level, reusable utilities.

This module provides common helper classes and functions used throughout the
library, such as a byte-based Enum, a high-resolution
timestamp function, and unit conversion helpers.
"""

import time
from enum import Enum

from mephew_python_commons import LoggerFactory

logger_factory = LoggerFactory(
    log_files_prefix="simple485_remastered",
)


class ByteEnum(bytes, Enum):
    """A custom Enum base class where members are `bytes` objects.

    This allows for the creation of enumerations whose members are byte
    literals and behave like `bytes` objects, which is useful for defining
    protocol control characters.

    Example:
        class ControlChars(ByteEnum):
            SOH = b'\\x01'
            ETX = b'\\x03'

        assert ControlChars.SOH == b'\\x01'
        assert isinstance(ControlChars.SOH, bytes)
    """

    def __new__(cls, value):
        # This ensures the enum member is created as a `bytes` instance.
        return bytes.__new__(cls, value)


def get_milliseconds() -> int:
    """Returns the time of a clock that only moves forward, in milliseconds.

    This provides a high-resolution timestamp suitable for calculating
    timeouts and round-trip times within the communication protocol. A
    correction of the system clock does not change it. The start of the clock
    is arbitrary, so only differences between two timestamps have a meaning.

    Returns:
        int: The current time in milliseconds.
    """
    return round(time.monotonic() * 1000)


def microseconds_to_seconds(microseconds: int | float) -> float:
    """Converts a value from microseconds to seconds.

    Args:
        microseconds (int | float): The time duration in microseconds.

    Returns:
        float: The equivalent time duration in seconds.
    """
    return microseconds * 1e-6
