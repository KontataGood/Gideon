"""Single-attempt SDK calls with a bounded phase timeout."""

from collections.abc import Callable
from typing import TypeVar

from gideon.config.timeouts import DEFAULT_TIMEOUTS
from gideon.core.request_control import (
    RequestCancelled, RequestTimedOut, checkpoint, transport_timeout,
)

T = TypeVar("T")


class ProviderError(RuntimeError):
    """A provider request failed without a usable response."""


class ProviderTimeout(ProviderError):
    """The provider's own transport timed out."""


def call_once(send: Callable[[float], T], timeouts: tuple[type[Exception], ...]) -> T:
    budget = transport_timeout(DEFAULT_TIMEOUTS.transport_seconds)
    try:
        result = send(budget)
    except (RequestCancelled, RequestTimedOut):
        raise
    except (TimeoutError, *timeouts):
        failure = ProviderTimeout("Provider timeout.")
    except Exception:
        failure = ProviderError("Provider request failed.")
    else:
        checkpoint()
        return result

    # Cancellation and the overall deadline take precedence over a late error.
    # Raise outside the handler to avoid retaining the SDK exception as context.
    checkpoint()
    raise failure
