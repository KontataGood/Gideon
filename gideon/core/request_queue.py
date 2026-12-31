"""Opt-in bounded execution for independent conversations."""

from collections import OrderedDict
from collections.abc import Callable
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from threading import Condition, Event, Thread, current_thread
from time import monotonic

from gideon.ai.isolation import cleanup_pending, confirm_exit
from gideon.core.agent import Agent
from gideon.core.outcome import Outcome
from gideon.core.request_control import RequestCancelled, RequestControl, RequestTimedOut, current_request_id


_queue_id = ContextVar("gideon_queue_id", default=None)


def in_queue_request() -> bool:
    uid = _queue_id.get()
    return uid is not None and uid == current_request_id()


class Rejected(RuntimeError):
    """No work accepted. Codes are busy, overflow or closed."""


def validate_wait_limit(timeout: float) -> None:
    if type(timeout) not in (int, float) or not 0 <= timeout <= 3600:
        raise ValueError("Expected a wait from 0 to 3600 seconds.")


class Ticket:
    def __init__(self, request_id: str):
        self._id = request_id
        self._ready = Event()
        self._result: tuple[str | None, Outcome] | None = None

    @property
    def request_id(self) -> str:
        return self._id

    def result(self, *, timeout: float = 0) -> tuple[str | None, Outcome]:
        """A wait timeout never resubmits or cancels the request."""
        validate_wait_limit(timeout)
        if not self._ready.wait(timeout):
            raise TimeoutError("Request still pending.")
        assert self._result is not None
        return self._result

    def _finish(self, result: tuple[str | None, Outcome]) -> None:
        self._result = result
        self._ready.set()


@dataclass(repr=False)
class _Job:
    agent: Agent
    text: str
    control: RequestControl
    ticket: Ticket = field(init=False)

    def __post_init__(self):
        self.ticket = Ticket(self.control.request_id)


class RequestQueue:
    """One owner must stop this queue before releasing its agents."""

    def __init__(
        self, *, workers: int = 2, capacity: int = 8,
        clock: Callable[[], float] = monotonic,
    ):
        if type(workers) is not int or not 1 <= workers <= 8:
            raise ValueError("Expected 1 to 8 workers.")
        if type(capacity) is not int or not 0 <= capacity <= 128:
            raise ValueError("Expected 0 to 128 waiting slots.")
        self._clock = clock
        self._limit = workers + capacity
        self._condition = Condition()
        self._waiting: OrderedDict[str, _Job] = OrderedDict()
        self._running: dict[str, _Job] = {}
        self._closed = False
        self._owned = False
        self._admitting = 0
        self._unconfirmed: set[str] = set()
        self._workers: list[Thread] = []
        self._count = workers

    def claim_owner(self) -> None:
        """Transfer lifecycle ownership once, without waiting under a host lock."""
        if not self._condition.acquire(blocking=False):
            raise RuntimeError("Queue is busy.")
        try:
            if self._closed or self._owned:
                raise RuntimeError("Queue is closed or already owned.")
            self._owned = True
        finally:
            self._condition.release()

    def submit(self, agent: Agent, text: str, *, timeout: float | None = None) -> Ticket:
        if not isinstance(agent, Agent) or type(text) is not str:
            raise TypeError("Expected an Agent and text.")
        if timeout is not None and (type(timeout) not in (int, float) or not 0 < timeout <= 3600):
            raise ValueError("Expected a positive timeout up to 3600 seconds.")
        with self._condition:
            if self._closed:
                raise Rejected("closed")
            waiting = tuple(self._waiting.items())
            self._admitting += 1
        try:
            # Injected clocks may block. Never hold the lifecycle lock across them.
            for key, pending in waiting:
                try:
                    pending.control.check()
                except (RequestCancelled, RequestTimedOut):
                    with self._condition:
                        if self._waiting.get(key) is pending:
                            del self._waiting[key]
                            pending.ticket._finish((None, Outcome("failed", "deadline", 0, 0)))
            with self._condition:
                if self._closed:
                    raise Rejected("closed")
            limits = (timeout, agent.request_timeout)
            budget = min((v for v in limits if v is not None), default=None)
            job = _Job(agent, text, RequestControl(timeout=budget, clock=self._clock))
        finally:
            with self._condition:
                self._admitting -= 1
        with self._condition:
            if self._closed:
                raise Rejected("closed")
            jobs = (*self._running.values(), *self._waiting.values())
            if any(j.agent.conversation_key == agent.conversation_key for j in jobs):
                raise Rejected("busy")
            if len(jobs) >= self._limit:
                raise Rejected("overflow")
            if not self._workers:
                try:
                    for _ in range(self._count):
                        worker = Thread(target=self._work, name="gideon-request", daemon=False)
                        worker.start()
                        self._workers.append(worker)
                except BaseException:
                    self._closed = True
                    self._condition.notify_all()
                    raise
            self._waiting[job.ticket.request_id] = job
            self._condition.notify()
            return job.ticket

    def cancel(self, request_id: str) -> bool:
        with self._condition:
            job = self._waiting.pop(request_id, None)
            if job is not None:
                job.control.cancel()
                job.ticket._finish((None, Outcome("failed", "cancelled", 0, 0)))
                return True
            job = self._running.get(request_id)
            if job is None:
                return False
            job.control.cancel()
            return True

    def _work(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._waiting)
                if self._closed:
                    return
                key, job = self._waiting.popitem(last=False)
                self._running[key] = job
            try:
                context = Context()
                context.run(_queue_id.set, key)
                result = context.run(
                    job.agent.process_result, job.text, control=job.control,
                )
            except BaseException:
                # Agent.process_result has already handled ordinary failures.
                # A worker interruption cannot leave tickets stranded or
                # imply it is safe to retry a potentially completed action.
                self.stop(timeout=0)
                result = (None, Outcome("uncertain", "worker_interrupted", 0, 1))
            with self._condition:
                if cleanup_pending(key):
                    self._unconfirmed.add(key)
                    self._closed = True
                    for pending in tuple(self._waiting):
                        self.cancel(pending)
                    self._condition.notify_all()
                del self._running[key]
                job.ticket._finish(result)
            del context, job, result

    def stop(self, *, timeout: float = 0) -> bool:
        """Close admission, signal every active request and join within one budget."""
        validate_wait_limit(timeout)
        end = monotonic() + timeout
        with self._condition:
            self._closed = True
            for key in tuple(self._waiting):
                self.cancel(key)
            for job in self._running.values():
                job.control.cancel()
            self._condition.notify_all()
        if current_thread() in self._workers:
            return False
        for worker in self._workers:
            worker.join(max(0, end - monotonic()))
        if any(worker.is_alive() for worker in self._workers):
            return False
        with self._condition:
            pending = tuple(self._unconfirmed)
        for key in pending:
            if confirm_exit(key, max(0, end - monotonic())):
                with self._condition:
                    self._unconfirmed.discard(key)
        with self._condition:
            return not self._unconfirmed and not self._admitting
