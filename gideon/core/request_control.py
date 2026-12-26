"""Cooperative cancellation for synchronous request boundaries."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from math import isfinite
from threading import Event
from time import monotonic


class RequestCancelled(Exception):
    """No further steps may start."""


class RequestTimedOut(TimeoutError):
    """The shared monotonic deadline has elapsed."""


class RequestControl:
    def __init__(
        self, *, timeout: float | None = None, clock: Callable[[], float] = monotonic,
    ):
        if timeout is not None and (
            type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0
        ):
            raise ValueError("Expected a positive finite timeout in seconds.")
        self._clock = clock
        self._deadline = None if timeout is None else clock() + timeout
        self._cancelled = Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def remaining(self) -> float | None:
        if self._cancelled.is_set():
            raise RequestCancelled()
        if self._deadline is None:
            return None
        seconds = self._deadline - self._clock()
        if not isfinite(seconds) or seconds <= 0:
            raise RequestTimedOut()
        return seconds

    def check(self) -> None:
        self.remaining()


def transport_timeout(maximum: float) -> float:
    control = _current.get()
    remaining = control.remaining() if control is not None else None
    return maximum if remaining is None else min(maximum, remaining)


# Keep control metadata outside model-supplied tool arguments.
_current: ContextVar[RequestControl | None] = ContextVar("gideon_request", default=None)


@contextmanager
def request_scope(control: RequestControl) -> Iterator[None]:
    token = _current.set(control)
    try:
        control.check()
        yield
    finally:
        _current.reset(token)


def checkpoint() -> None:
    control = _current.get()
    if control is not None:
        control.check()
