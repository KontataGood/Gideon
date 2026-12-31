"""Session-only permissions for trusted local callers. No model-facing API."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from math import ceil, isfinite
from threading import Lock
from time import monotonic


class Origin(Enum):
    DIRECT = "direct"
    AI = "ai"


class ToolName(Enum):
    PROCESS = "process"
    APPLICATION = "open_application"


class Operation(Enum):
    CHECK = "check"
    STOP = "stop"
    OPEN = "open"


@dataclass(frozen=True, slots=True)
class Scope:
    origin: Origin
    tool: ToolName
    operation: Operation
    resource: str = field(repr=False)

    def __post_init__(self):
        if (
            type(self.origin) is not Origin
            or type(self.tool) is not ToolName
            or type(self.operation) is not Operation
            or (self.tool, self.operation) not in {
                (ToolName.PROCESS, Operation.CHECK),
                (ToolName.PROCESS, Operation.STOP),
                (ToolName.APPLICATION, Operation.OPEN),
            }
        ):
            raise ValueError("Unsupported permission scope.")
        if (
            type(self.resource) is not str
            or not re.fullmatch(r"[\w][\w .-]{0,127}", self.resource)
            or self.resource.endswith((" ", "."))
        ):
            raise ValueError("An exact local name is required.")


@dataclass(frozen=True, slots=True)
class _Grant:
    expires_at: float


@dataclass(frozen=True, slots=True)
class Permit:
    """Both closures share a single consumption flag, even across copies."""

    valid: Callable[[], bool]
    consume: Callable[[], bool]


class LocalPermissions:
    MAX_SECONDS = 300

    def __init__(self, *, clock: Callable[[], float] = monotonic):
        self._clock = clock
        self._lock = Lock()
        self._grants: dict[Scope, _Grant] = {}
        self._last: float | None = None

    def _now(self) -> float | None:
        """Under the manager lock, invalidate grants on loss of clock continuity."""
        try:
            now = self._clock()
            if (type(now) in (int, float) and isfinite(now)
                    and (self._last is None or now >= self._last)):
                self._last = now
                return now
        except Exception:
            pass
        except BaseException:
            # An interrupted time check must not leave a confirmed permit reusable.
            self._grants.clear()
            raise
        self._grants.clear()
        return None

    def grant(self, scope: Scope, seconds: int) -> None:
        if type(scope) is not Scope:
            raise ValueError("Expected an exact scope.")
        if type(seconds) is not int or not 1 <= seconds <= self.MAX_SECONDS:
            raise ValueError("Invalid permission lifetime.")
        with self._lock:
            now = self._now()
            if now is None:
                raise ValueError("Invalid clock reading.")
            self._grants = {s: g for s, g in self._grants.items() if now < g.expires_at}
            self._grants[scope] = _Grant(now + seconds)

    def revoke(self, scope: Scope) -> None:
        with self._lock:
            self._grants.pop(scope, None)

    def active(self) -> tuple[tuple[Scope, int], ...]:
        """Trusted local display only. Never use this snapshot for authorization."""
        with self._lock:
            now = self._now()
            if now is None:
                return ()
            return tuple(
                (scope, ceil(grant.expires_at - now))
                for scope, grant in self._grants.items()
                if now < grant.expires_at
            )

    def prepare(
        self, scope: Scope, confirm: Callable[[], bool] | None = None,
    ) -> Permit | None:
        if type(scope) is not Scope:
            return None
        with self._lock:
            grant = self._grants.get(scope)
            now = self._now()
            if grant is None or now is None or now >= grant.expires_at:
                return None

        # Never hold the lock across user interaction. Re-check the same
        # grant by identity so revocation followed by reissue invalidates it.
        if scope.operation is not Operation.CHECK or confirm is not None:
            if confirm is None or confirm() is not True:
                return None

        used = False

        def check(consume: bool) -> bool:
            nonlocal used
            with self._lock:
                if used or self._grants.get(scope) is not grant:
                    return False
                now = self._now()
                if now is None or now >= grant.expires_at:
                    return False
                used = consume
                return True

        if not check(False):
            return None
        return Permit(lambda: check(False), lambda: check(True))
