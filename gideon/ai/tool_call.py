from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolCall:
    """Один запрос AI на выполнение инструмента."""

    tool_name: str
    arguments: dict[str, Any]
    call_id: str | None = None


@dataclass(frozen=True)
class ToolCallBatch:
    """Набор вызовов инструментов из одного ответа AI."""

    calls: list[ToolCall]