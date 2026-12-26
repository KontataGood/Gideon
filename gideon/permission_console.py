"""In-process command interface for a dedicated, trusted local view only."""

from collections.abc import Callable
from secrets import token_hex
from threading import Lock
from time import monotonic

from gideon.permissions import LocalPermissions, Operation, Origin, Scope, ToolName


def _describe(scope: Scope) -> str:
    return (
        f"{scope.origin.value} {scope.tool.value} "
        f"{scope.operation.value} {scope.resource!r}"
    )


class PermissionConsole:
    """The host supplies a private prompt channel, never the chat input."""

    def __init__(self, manager: LocalPermissions, ask_local: Callable[[str], str]):
        self._manager = manager
        self._ask = ask_local
        self._lock = Lock()

    def _approved(self, question: str) -> bool:
        challenge = token_hex(5)
        deadline = monotonic() + 30
        answer = self._ask(f"{question} | type exactly {challenge}")
        return monotonic() < deadline and type(answer) is str and answer == challenge

    def manage_once(self) -> str:
        """Read one command exclusively from the private channel."""
        if not self._lock.acquire(blocking=False):
            return "busy"
        try:
            line = self._ask("permissions> ")
            if type(line) is not str or len(line) > 256 or not line.isprintable():
                return "invalid"
            if line == "list":
                return "\n".join(
                    f"{_describe(scope)} {seconds}s"
                    for scope, seconds in self._manager.active()
                ) or "empty"
            command, origin, tool, operation, rest = line.split(" ", 4)
            if command == "grant":
                ttl, resource = rest.split(" ", 1)
                if not ttl.isascii() or not ttl.isdecimal():
                    return "invalid"
                seconds = int(ttl)
                if not 1 <= seconds <= self._manager.MAX_SECONDS:
                    return "invalid"
            elif command == "revoke":
                resource = rest
            else:
                return "invalid"
            scope = Scope(Origin(origin), ToolName(tool), Operation(operation), resource)
            if command == "revoke":
                self._manager.revoke(scope)
                return "revoked"
            if not self._approved(f"Grant {_describe(scope)} for {seconds}s"):
                return "denied"
            self._manager.grant(scope, seconds)
            return "granted"
        except ValueError:
            return "invalid"
        except (EOFError, KeyboardInterrupt, OSError):
            return "denied"
        finally:
            self._lock.release()

    def confirm(self, origin: str, name: str, arguments: dict) -> bool:
        """Use only as confirm_tool alongside the same LocalPermissions instance."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if name == "process" and set(arguments) == {"action", "process"}:
                operation = Operation(arguments["action"])
                resource = arguments["process"]
            elif name == "open_application" and set(arguments) == {"application"}:
                operation = Operation.OPEN
                resource = arguments["application"]
            else:
                return False
            scope = Scope(Origin(origin), ToolName(name), operation, resource)
            if not any(scope == active for active, _ in self._manager.active()):
                return False
            warning = " (ALL matching instances)" if operation is Operation.STOP else ""
            return self._approved(f"Run once {_describe(scope)}{warning}")
        except (ValueError, TypeError, EOFError, KeyboardInterrupt, OSError):
            return False
        finally:
            self._lock.release()
