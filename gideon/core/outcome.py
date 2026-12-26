"""Request-scoped execution counters. Never store tool inputs or outputs."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class Outcome:
    status: Literal["success", "failed", "partial", "uncertain"]
    reason: str
    completed: int
    uncertain: int


@dataclass
class _Progress:
    completed: int = 0
    uncertain: int = 0
    failed_tool: bool = False

    def finish(self, reason: str) -> Outcome:
        if self.uncertain:
            status = "uncertain"
        elif reason == "ok":
            status = "success"
        elif self.completed:
            status = "partial"
        else:
            status = "failed"
        return Outcome(status, reason, self.completed, self.uncertain)


_progress: ContextVar[_Progress | None] = ContextVar("gideon_progress", default=None)


@contextmanager
def track_request() -> Iterator[_Progress]:
    progress = _Progress()
    token = _progress.set(progress)
    try:
        yield progress
    finally:
        _progress.reset(token)


@contextmanager
def tool_invocation(*, pure: bool) -> Iterator[None]:
    progress = _progress.get()
    try:
        yield
    except Exception:
        if progress is not None:
            progress.failed_tool = True
            if not pure:
                progress.uncertain += 1
        raise
    else:
        if progress is not None:
            progress.completed += 1
