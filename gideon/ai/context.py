from typing import Any

from gideon.ai.tool_call import ToolCall


class ContextManager:
    """Управляет контекстом текущего диалога Gideon."""

    def __init__(self, system_prompt: str):
        self._system_prompt = system_prompt
        self._messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": system_prompt,
            }
        ]

    def add_user_message(self, text: str) -> None:
        self._messages.append({
            "role": "user",
            "content": text,
        })

    def add_assistant_message(self, text: str) -> None:
        self._messages.append({
            "role": "assistant",
            "content": text,
        })

    def add_tool_calls(self, calls: list[ToolCall]) -> None:
        self._messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": call.tool_name,
                        "arguments": call.arguments,
                    }
                }
                for call in calls
            ],
        })

    def add_tool_result(self, tool_name: str, result: Any) -> None:
        self._messages.append({
            "role": "tool",
            "tool_name": tool_name,
            "content": str(result),
        })

    def get_messages(self) -> list[dict[str, Any]]:
        return list(self._messages)

    def clear(self) -> None:
        self._messages = [{
            "role": "system",
            "content": self._system_prompt,
        }]