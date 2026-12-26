import logging
from threading import Lock
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from gideon.core.event import Event
from gideon.core.outcome import tool_invocation
from gideon.core.request_control import RequestCancelled, RequestTimedOut, checkpoint
from gideon.core.event_type import EventType
from gideon.journal import Action, DecisionJournal, Reason
from gideon.permissions import LocalPermissions, Operation, Origin, Permit, Scope, ToolName
from gideon.tools.builtin.calculator import CalculatorTool
from gideon.tools.builtin.open_application import OpenApplicationTool
from gideon.tools.builtin.open_url import OpenUrlTool
from gideon.tools.builtin.process import ProcessTool
from gideon.tools.registry import ToolRegistry
from gideon.tools.limits import check_batch


logger = logging.getLogger(__name__)


_effect_slot = Lock()


class EffectBusy(RuntimeError):
    """Another potentially effectful batch is already being handled."""


class ToolPermissionDenied(PermissionError):
    """No explicit permission for this invocation."""

    def __init__(self, message: str, reason: Reason = Reason.DENIED):
        super().__init__(message)
        self.reason = reason


ConfirmTool = Callable[[str, str, dict[str, Any]], bool]


class ToolExecutor:
    """Выполняет инструменты через ToolRegistry с проверкой аргументов."""

    def __init__(
        self, registry: ToolRegistry, event_bus, *,
        confirm_tool: ConfirmTool | None = None,
        permissions: LocalPermissions | None = None,
    ):
        self.journal = DecisionJournal()
        self._permissions = permissions
        self._registry = registry
        self._event_bus = event_bus
        self._confirm_tool = confirm_tool

    def execute(self, tool_name: str, **kwargs: Any) -> Any:
        return self._execute_batch("direct", [(tool_name, kwargs)])[0]

    def execute_ai_batch(self, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        return self._execute_batch("ai", calls)

    def _execute_batch(self, source, calls):
        # Resolve every tool before asking for consent or publishing events.
        if not isinstance(calls, (list, tuple)):
            raise TypeError("Tool calls must be a sequence.")
        check_batch(calls)
        prepared = []
        for name, arguments in calls:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Tool name must be a non-empty string.")
            if not isinstance(arguments, dict):
                raise TypeError("Tool arguments must be an object.")
            tool = self._registry.get(name)
            if tool is None:
                raise ValueError(f"Tool '{name}' is not registered.")
            snapshot = deepcopy(arguments)
            self._validate_arguments(tool.parameters, snapshot)
            prepared.append((tool, name, snapshot))

        # Check bounded pure calculations before a mixed batch can cause effects.
        if any(type(tool) is not CalculatorTool for tool, _, _ in prepared):
            for tool, _, snapshot in prepared:
                if type(tool) is CalculatorTool:
                    tool.execute(**snapshot)

        if all(type(tool) is CalculatorTool for tool, _, _ in prepared):
            return self._dispatch(source, prepared)
        checkpoint()
        if not _effect_slot.acquire(blocking=False):
            raise EffectBusy()
        try:
            return self._dispatch(source, prepared)
        finally:
            _effect_slot.release()

    def _dispatch(self, source, prepared):
        permits = []
        for item in prepared:
            checkpoint()
            permits.append(self._prepare(source, *item))
        checkpoint()
        for (tool, _, args), permit in zip(prepared, permits, strict=True):
            if permit is not None and not permit.valid():
                self._record(tool, args, Reason.STALE)
                raise ToolPermissionDenied("Permission changed during preparation.")

        # Record approvals for the entire batch before the first effect.
        for tool, _, args in prepared:
            if type(tool) is not CalculatorTool:
                self._record(tool, args, Reason.CONFIRMED)

        return [
            self._run(*item, permit)
            for item, permit in zip(prepared, permits, strict=True)
        ]

    def _record(self, tool, args, reason: Reason) -> None:
        action = Action.OTHER
        if type(tool) is OpenApplicationTool:
            action = Action.APPLICATION
        elif type(tool) is OpenUrlTool:
            action = Action.URL
        elif type(tool) is ProcessTool:
            action = {"check": Action.CHECK, "stop": Action.STOP}.get(args["action"], Action.OTHER)
        try:
            written = self.journal.record(action, reason)
        except Exception:
            written = False
        if written is not True:
            raise ToolPermissionDenied("Permission journal unavailable.")

    def _prepare(self, source, tool, name, snapshot) -> Permit | None:
        try:
            return self._authorize(source, tool, name, snapshot)
        except ToolPermissionDenied as error:
            self._record(tool, snapshot, error.reason)
            raise
        except Exception:
            self._record(tool, snapshot, Reason.ERROR)
            raise ToolPermissionDenied("Permission check failed.") from None

    def _authorize(self, source, tool, name, snapshot) -> Permit | None:
        if type(tool) is CalculatorTool:
            return None
        if self._confirm_tool is None:
            raise ToolPermissionDenied("Confirmation unavailable.", Reason.NO_CONFIRMATION)

        def confirm():
            return self._confirm_tool(source, name, deepcopy(snapshot))

        if self._permissions is None:
            if confirm() is not True:
                raise ToolPermissionDenied("Tool invocation was not confirmed.")
            return None

        try:
            if type(tool) is ProcessTool and set(snapshot) == {"action", "process"}:
                operation = Operation(snapshot["action"])
                resource = snapshot["process"]
            elif type(tool) is OpenApplicationTool and set(snapshot) == {"application"}:
                operation = Operation.OPEN
                resource = snapshot["application"]
            else:
                raise ToolPermissionDenied("No permission mapping for this tool.", Reason.UNSUPPORTED)
            scope = Scope(Origin(source), ToolName(name), operation, resource)
        except ValueError:
            raise ToolPermissionDenied("Unsupported permission scope.", Reason.UNSUPPORTED) from None

        permit = self._permissions.prepare(scope, confirm)
        if permit is None:
            raise ToolPermissionDenied("Permission denied.")
        return permit

    def _run(self, tool, tool_name, kwargs, permit):
        checkpoint()
        self._event_bus.publish(Event(
            type=EventType.TOOL_STARTED,
            data={"tool": tool_name, "arguments": deepcopy(kwargs)},
        ))

        try:
            checkpoint()
            # A synchronous event handler may revoke a previously checked grant.
            if permit is not None and not permit.consume():
                self._record(tool, kwargs, Reason.STALE)
                raise ToolPermissionDenied("Permission expired or revoked.")
            checkpoint()
            with tool_invocation(pure=type(tool) is CalculatorTool):
                result = tool.execute(**kwargs)
        except Exception as error:
            if isinstance(error, RequestCancelled):
                code = "cancelled"
            elif isinstance(error, RequestTimedOut):
                code = "deadline"
            elif isinstance(error, ToolPermissionDenied):
                code = "denied"
            else:
                code = "tool_failed"
                logger.error("Tool execution failed.")
            self._event_bus.publish(Event(
                type=EventType.TOOL_FAILED,
                data={"tool": tool_name, "error": code},
            ))
            raise

        self._event_bus.publish(Event(
            type=EventType.TOOL_FINISHED,
            data={"tool": tool_name, "result": result},
        ))
        return result

    @classmethod
    def _validate_arguments(cls, schema: dict[str, Any], arguments: dict[str, Any]) -> None:
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError("Tool parameter schema must describe an object.")

        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise ValueError("Tool parameter schema is malformed.")

        missing = [key for key in required if key not in arguments]
        if missing:
            raise ValueError(f"Missing required tool argument(s): {', '.join(missing)}")

        if schema.get("additionalProperties", False) is False:
            unexpected = [key for key in arguments if key not in properties]
            if unexpected:
                raise ValueError(f"Unexpected tool argument(s): {', '.join(unexpected)}")

        for name, value in arguments.items():
            definition = properties.get(name)
            if definition is None:
                continue
            if not isinstance(definition, dict):
                raise ValueError(f"Invalid schema for tool argument: {name}")
            expected = definition.get("type")
            if expected and not cls._matches_type(value, expected):
                raise TypeError(f"Tool argument '{name}' must be of type {expected}.")
            if "enum" in definition and value not in definition["enum"]:
                raise ValueError(f"Invalid value for tool argument '{name}'.")

    @staticmethod
    def _matches_type(value: Any, expected: str) -> bool:
        checks = {
            "object": lambda v: isinstance(v, dict),
            "array": lambda v: isinstance(v, list),
            "string": lambda v: isinstance(v, str),
            "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            "boolean": lambda v: isinstance(v, bool),
            "null": lambda v: v is None,
        }
        check = checks.get(expected)
        return check(value) if check else False
