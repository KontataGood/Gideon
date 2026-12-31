"""Cooperative cancellation for synchronous request boundaries."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from math import isfinite
from threading import Event, Lock
from time import monotonic
from uuid import uuid4

from gideon.config.timeouts import DEFAULT_TIMEOUTS, Timeouts


class RequestCancelled(Exception):
    """No further steps may start."""


class RequestTimedOut(TimeoutError):
    """The shared monotonic deadline has elapsed."""


def _sample(clock: Callable[[], float]) -> float | None:
    try:
        now = clock()
        if type(now) in (int, float) and isfinite(now):
            return now
    except Exception:
        pass
    return None


class RequestControl:
    def __init__(
        self, *, timeout: float | None = None, clock: Callable[[], float] = monotonic,
    ):
        if timeout is not None and (
            type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0
        ):
            raise ValueError("Expected a positive finite timeout in seconds.")
        self._clock = clock
        self._admitted_timeout = timeout
        self._started_at = None if timeout is None else _sample(clock)
        if timeout is not None and self._started_at is None:
            raise RequestTimedOut()
        self._deadline = None if timeout is None else self._started_at + timeout
        self._last_tick = self._started_at
        self._timing = Lock()
        self._cancelled = Event()
        self._binding = Lock()
        self._transport_task: asyncio.Task | None = None
        self._request_id = uuid4().hex

    @property
    def request_id(self) -> str:
        return self._request_id

    def cancel(self) -> None:
        with self._binding:
            if self._cancelled.is_set():
                return
            self._cancelled.set()
            task = self._transport_task
            if task is not None:
                task.get_loop().call_soon_threadsafe(task.cancel)

    @contextmanager
    def _bind(self, task: asyncio.Task) -> Iterator[None]:
        with self._binding:
            if self._cancelled.is_set():
                raise RequestCancelled()
            if self._transport_task is not None:
                raise RuntimeError("Request already owns a transport task.")
            self._transport_task = task
        try:
            yield
        finally:
            with self._binding:
                self._transport_task = None

    def _wait(self, seconds: float) -> None:
        self._cancelled.wait(seconds)

    def remaining(self) -> float | None:
        if self._cancelled.is_set():
            raise RequestCancelled()
        if self._deadline is None:
            return None
        with self._timing:
            lower = self._last_tick
            if lower is None:
                raise RequestTimedOut()
        # Do not hold a request lock across the injected clock.
        now = _sample(self._clock)
        # Cancellation can complete while the clock is being sampled, before
        # a scheduled task.cancel callback gets a chance to run.
        if self._cancelled.is_set():
            raise RequestCancelled()
        with self._timing:
            if self._last_tick is None or now is None or now < lower:
                self._last_tick = None
                raise RequestTimedOut()
            # Concurrent samples may finish out of order. Never restore budget.
            self._last_tick = max(now, self._last_tick)
            seconds = self._deadline - self._last_tick
            if not isfinite(seconds) or seconds <= 0:
                self._last_tick = None
                raise RequestTimedOut()
            # A same-tick subtraction can round above the original duration.
            return min(seconds, self._admitted_timeout)

    def check(self) -> None:
        self.remaining()


# Configuration and caller cancellation stay outside model-supplied arguments.
_current: ContextVar[tuple[RequestControl, RequestControl, float] | None] = ContextVar(
    "gideon_request", default=None,
)


def transport_timeout(maximum: float) -> float:
    active = _current.get()
    if active is None:
        return maximum
    caller, configured, phase = active
    budgets = (maximum, phase, caller.remaining(), configured.remaining())
    return min(value for value in budgets if value is not None)


def offline_remaining(seconds: int) -> float:
    """Reuse the admission deadline. Never start an unbounded offline call."""
    active = _current.get()
    if active is None:
        raise RuntimeError("Missing request scope.")
    caller, configured, phase = active
    remaining = caller.remaining()
    # Validate the original admission, even after time spent in the queue.
    if remaining is None or caller._admitted_timeout > seconds:
        raise RuntimeError("Missing offline admission deadline.")
    if phase < DEFAULT_TIMEOUTS.transport_seconds:
        return transport_timeout(seconds)
    return min(remaining, configured.remaining() or remaining)


def wait_for_cancellation(seconds: float) -> None:
    """Cooperative adapter pause. Return on normal expiry, raise on request stop."""
    if type(seconds) not in (float, int) or not 0 <= seconds <= 3600:
        raise ValueError("Expected a wait from 0 to 3600 seconds.")
    active = _current.get()
    if active is None:
        raise RuntimeError("Expected an active request.")
    caller, configured, _ = active
    budgets = (seconds, caller.remaining(), configured.remaining())
    caller._wait(min(value for value in budgets if value is not None))
    checkpoint()


@contextmanager
def request_scope(
    control: RequestControl, timeouts: Timeouts = DEFAULT_TIMEOUTS,
) -> Iterator[None]:
    configured = RequestControl(timeout=timeouts.request_seconds, clock=monotonic)
    token = _current.set((control, configured, timeouts.transport_seconds))
    try:
        checkpoint()
        yield
    finally:
        _current.reset(token)


def checkpoint() -> None:
    active = _current.get()
    if active is not None:
        caller, configured, _ = active
        caller.check()
        configured.check()


@contextmanager
def bind_transport_task() -> Iterator[None]:
    """Bind only a dedicated, single-use transport task to this request."""
    active = _current.get()
    task = asyncio.current_task()
    if active is None or task is None:
        raise RuntimeError("Expected a request and a dedicated task.")
    with active[0]._bind(task):
        yield


def current_request_id() -> str | None:
    """Expose correlation without sharing the cancellation authority."""
    active = _current.get()
    return active[0].request_id if active else None
