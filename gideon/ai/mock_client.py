from typing import Any

from gideon.ai.client import AIClient
from gideon.ai.tool_call import ToolCall, ToolCallBatch


class MockAIClient(AIClient):
    """Тестовый AI-клиент с тем же контрактом, что и реальные клиенты."""

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        think: bool = False,
    ) -> str | ToolCallBatch:
        if not messages:
            return "No messages received."

        text = messages[-1].get("content", "")
        if text == "test_tool":
            return ToolCallBatch(calls=[
                ToolCall(
                    tool_name="test",
                    arguments={"message": "Hello from Mock AI"},
                )
            ])

        return f"Mock AI received: {text}"
