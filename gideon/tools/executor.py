import logging
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from gideon.core.event import Event
from gideon.core.event_type import EventType
from gideon.tools.builtin.calculator import CalculatorTool
from gideon.tools.registry import ToolRegistry
from gideon.tools.limits import check_batch


logger = logging.getLogger(__name__)


class ToolPermissionDenied(PermissionError):
    """No explicit permission for this invocation."""


ConfirmTool = Callable[[str, str, dict[str, Any]], bool]


class ToolExecutor:
    """Выполняет инструменты через ToolRegistry с проверкой аргументов."""

    def __init__(self, registry: ToolRegistry, event_bus, *, confirm_tool: ConfirmTool | None = None):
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

        for tool, name, snapshot in prepared:
            if type(tool) is CalculatorTool:
                continue
            if (
                self._confirm_tool is None
                or self._confirm_tool(source, name, deepcopy(snapshot)) is not True
            ):
                raise ToolPermissionDenied("Tool invocation was not confirmed.")

        return [self._run(*item) for item in prepared]

    def _run(self, tool, tool_name, kwargs):
        self._event_bus.publish(Event(
            type=EventType.TOOL_STARTED,
            data={"tool": tool_name, "arguments": deepcopy(kwargs)},
        ))

        try:
            result = tool.execute(**kwargs)
        except Exception as error:
            logger.exception("Tool execution failed: %s", tool_name)
            self._event_bus.publish(Event(
                type=EventType.TOOL_FAILED,
                data={"tool": tool_name, "error": str(error)},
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
