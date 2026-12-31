"""Local-only identity checks. Native pinning belongs to a trusted adapter."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock
from typing import Protocol

from gideon.permissions import LocalPermissions, Origin, Scope, ToolName


def _positive(*values: int) -> None:
    if any(type(v) is not int or v <= 0 for v in values):
        raise ValueError("Expected a positive identity component.")


def _identifier(value: str) -> None:
    if type(value) is not str or not re.fullmatch(r"[\w][\w.-]{0,127}", value):
        raise ValueError("Invalid identity component.")


@dataclass(frozen=True, slots=True, repr=False)
class FileIdentity:
    path: str
    volume: str
    object_id: str
    revision: int
    symlink_free: bool

    def __post_init__(self):
        # Strict adapter interchange format. Never normalize untrusted input.
        if (
            self.symlink_free is not True
            or type(self.path) is not str
            or len(self.path) > 4096
            or not self.path.startswith("/")
            or any(
                not re.fullmatch(r"[\w.-][\w .-]{0,254}", part)
                or part.endswith((" ", "."))
                for part in self.path[1:].split("/")
            )
        ):
            raise ValueError("Expected a verified canonical path.")
        _identifier(self.volume)
        _identifier(self.object_id)
        _positive(self.revision)


@dataclass(frozen=True, slots=True, repr=False)
class Application:
    app_id: str
    revision: int
    file: FileIdentity

    def __post_init__(self):
        _identifier(self.app_id)
        _positive(self.revision)
        if type(self.file) is not FileIdentity:
            raise ValueError("Missing executable identity.")


@dataclass(frozen=True, slots=True, repr=False)
class Process:
    pid: int
    started: int
    app: Application

    def __post_init__(self):
        _positive(self.pid, self.started)
        if type(self.app) is not Application:
            raise ValueError("Missing application identity.")


@dataclass(frozen=True, slots=True, repr=False)
class Window:
    handle: int
    generation: int
    owner: Process

    def __post_init__(self):
        _positive(self.handle, self.generation)
        if type(self.owner) is not Process:
            raise ValueError("Missing window owner.")


Target = Application | Process | Window


class LocalSession:
    """Host-owned object unique to one authenticated local connection."""


class Resolver(Protocol):
    def resolve(self, scope: Scope) -> Target | None:
        """Return exactly one verified target or None for any uncertainty."""
        ...


class LocalChannel(Protocol):
    def session(self) -> LocalSession | None: ...
    def confirm(self, scope: Scope, target: Target) -> bool: ...


@dataclass(frozen=True, slots=True)
class Approval:
    scope: Scope
    consume: Callable[[Scope, Target], bool] = field(repr=False)


class ResourceGuard:
    def __init__(self, grants: LocalPermissions, platform: Resolver, channel: LocalChannel):
        self._grants = grants
        self._platform = platform
        self._channel = channel

    def prepare(self, scope: Scope) -> Approval | None:
        if type(scope) is not Scope or scope.origin is not Origin.DIRECT:
            return None
        try:
            # Avoid even inspecting a resource without an existing grant.
            # prepare() and consume() remain authoritative for authorization.
            if not any(active == scope for active, _ in self._grants.active()):
                return None
            session = self._channel.session()
            if type(session) is not LocalSession:
                return None
            target = self._platform.resolve(scope)
            allowed = (Application,) if scope.tool is ToolName.APPLICATION else (Process, Window)
            if type(target) not in allowed:
                return None

            def current() -> bool:
                observed = self._platform.resolve(scope)
                return (
                    type(observed) is type(target)
                    and observed == target
                    and self._channel.session() is session
                )

            def confirm() -> bool:
                return current() and self._channel.confirm(scope, target) is True

            permit = self._grants.prepare(scope, confirm)
            if permit is None or not current() or not permit.valid():
                return None
        except Exception:
            # No fallback to name-based execution on adapter failure.
            return None

        lock = Lock()
        attempted = False

        def consume(request: Scope, pinned: Target) -> bool:
            # Even a failed attempt invalidates copies of this approval.
            nonlocal attempted
            with lock:
                if attempted:
                    return False
                attempted = True
            try:
                return (
                    type(request) is Scope and request == scope
                    and type(pinned) is type(target) and pinned == target
                    and permit.valid() and current() and permit.consume()
                )
            except Exception:
                return False

        return Approval(scope, consume)
