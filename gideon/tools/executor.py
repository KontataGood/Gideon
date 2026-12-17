import logging
from typing import Any

from gideon.core.event import Event
from gideon.core.event_type import EventType
from gideon.tools.registry import ToolRegistry


logger = logging.getLogger(__name__)


class ToolExecutor:
    """Выполняет инструменты через ToolRegistry с проверкой аргументов."""

    def __init__(self, registry: ToolRegistry, event_bus):
        self._registry = registry
        self._event_bus = event_bus

    def execute(self, tool_name: str, **kwargs: Any) -> Any:
        """Проверяет вызов, публикует события и выполняет инструмент."""
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError("Tool name must be a non-empty string.")
        if not isinstance(kwargs, dict):  # Defensive; **kwargs normally guarantees this.
            raise TypeError("Tool arguments must be an object.")

        tool = self._registry.get(tool_name)
        if tool is None:
            raise ValueError(f"Tool '{tool_name}' is not registered.")

        self._validate_arguments(tool.parameters, kwargs)

        self._event_bus.publish(Event(
            type=EventType.TOOL_STARTED,
            data={"tool": tool_name, "arguments": kwargs.copy()},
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
        return check(value) if check else True
