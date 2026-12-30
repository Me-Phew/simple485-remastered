"""Custom exceptions used within the library.

This module defines a hierarchy of exceptions for handling errors that
occur during the request-response cycle, particularly from the Master's
perspective.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Response


class RequestException(Exception):
    """Base exception for errors that occur during a request.

    This exception is raised for general request failures and serves as the
    base class for more specific request-related errors. It encapsulates the
    `Response` object that was received, which may contain error details
    from the slave or indicate a malformed reply.

    Attributes:
        response (Response): The response object associated with the failed
            request. This could be a valid response indicating an error, or
            a partially formed response in case of communication issues.
    """

    def __init__(self, response: "Response"):
        """Initializes the RequestException.

        Args:
            response (Response): The response object associated with the
                exception.
        """
        self.response = response
        super().__init__(str(response))


class MaxRetriesExceededException(RequestException):
    """Raised when a request fails after the maximum number of retries.

    This exception typically occurs when a Master sends a request multiple times
    but fails to receive a valid or timely response from the Slave. It indicates
    a more severe communication problem, such as the Slave being offline or
    unresponsive.
    """

    pass


class BusUnavailableException(RuntimeError):
    """Raised when the bus is not running, so nothing can be sent.

    The communications thread has ended, the serial port is closed or the
    thread is stuck. A request that was in progress when it happened gets this
    exception too.
    """

    pass


class BroadcastNotSentException(Exception):
    """Raised when a broadcast could not be put on the bus in time.

    The message has been removed from the output queue and will not be sent later.
    """

    pass


class RequestPreemptedException(Exception):
    """Raised when a priority broadcast took the place of a request or a broadcast.

    A preempted request may already have reached its slave.
    """

    pass


class PreemptedByPriorityRequestException(RequestPreemptedException):
    """Raised when a priority request to one slave took the place of a request or a broadcast.

    It says nothing about the slave of the preempted request: that one may be silent, slow or fine.

    Attributes:
        was_sent (bool): True if the message has been on the line, so it may have reached its slave.
            False if it certainly has not.
    """

    def __init__(self, message: str, *, was_sent: bool):
        self.was_sent = was_sent
        super().__init__(message)
