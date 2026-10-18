from typing import Any

from ollama import Client

from gideon.ai.client import AIClient
from gideon.ai.tool_call import ToolCall, ToolCallBatch


class OllamaClient(AIClient):

    def __init__(
        self,
        model: str,
        host: str = "http://localhost:11434",
    ):
        self._model = model
        self._client = Client(host=host)

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        think: bool = False,
    ) -> str | ToolCallBatch:
        response = self._client.chat(
            model=self._model,
            messages=messages,
            tools=tools or [],
            think=think,
        )

        message = response["message"]
        raw_calls = message.get("tool_calls") or []

        if raw_calls:
            calls = []

            for raw_call in raw_calls:
                function = raw_call["function"]
                name = function["name"]
                arguments = function.get("arguments") or {}

                if not isinstance(name, str) or not name:
                    raise ValueError("AI returned an invalid tool name.")

                if not isinstance(arguments, dict):
                    raise ValueError(
                        f"AI returned invalid arguments for tool '{name}'."
                    )

                calls.append(
                    ToolCall(
                        tool_name=name,
                        arguments=arguments,
                    )
                )

            return ToolCallBatch(calls=calls)

        return message.get("content") or ""