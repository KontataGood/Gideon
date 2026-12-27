from typing import Any

from gideon.ai.tool_call import ToolCall


class ContextManager:
    """Управляет контекстом текущего диалога Gideon."""

    def __init__(self, system_prompt: str, max_messages: int | None = None):
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise ValueError("System prompt must be a non-empty string.")
        if max_messages is not None and (
            not isinstance(max_messages, int) or isinstance(max_messages, bool)
            or max_messages < 2
        ):
            raise ValueError("max_messages must be an integer greater than or equal to 2.")

        self._system_prompt = system_prompt
        self._max_messages = max_messages
        self._messages: list[dict[str, Any]] = []
        self.clear()

    def add_user_message(self, text: str) -> None:
        self._messages.append({"role": "user", "content": text})
        self._trim_history()

    def add_assistant_message(self, text: str) -> None:
        self._messages.append({"role": "assistant", "content": text})
        self._trim_history()

    def add_tool_calls(self, calls: list[ToolCall]) -> None:
        self._messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {"name": call.tool_name, "arguments": call.arguments},
                    **({"id": call.call_id} if call.call_id is not None else {}),
                }
                for call in calls
            ],
        })
        self._trim_history()

    def add_tool_result(self, tool_name: str, result: Any) -> None:
        self._messages.append({
            "role": "tool",
            "tool_name": tool_name,
            "content": str(result),
        })
        self._trim_history()

    def get_messages(self) -> list[dict[str, Any]]:
        # Return a copy so callers cannot mutate the internal history.
        return [message.copy() for message in self._messages]

    def clear(self) -> None:
        self._messages = [{"role": "system", "content": self._system_prompt}]

    def _trim_history(self) -> None:
        """Drop oldest complete user turns while retaining the system prompt."""
        if self._max_messages is None:
            return

        while len(self._messages) - 1 > self._max_messages:
            # A turn starts with a user message. Remove through the next user
            # message, but never remove the newest turn.
            user_indexes = [
                index for index, message in enumerate(self._messages)
                if message.get("role") == "user"
            ]
            if len(user_indexes) < 2:
                # A single unusually large turn is kept intact rather than
                # leaving orphaned tool-call/result messages.
                break
            del self._messages[user_indexes[0]:user_indexes[1]]
