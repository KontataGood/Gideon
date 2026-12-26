import json
from typing import Any

from gideon.config.timeouts import DEFAULT_TIMEOUTS
from gideon.ai.client import AIClient
from gideon.ai.transport import call_once
from gideon.ai.tool_call import ToolCall, ToolCallBatch


class OpenAIClient(AIClient):
    """Клиент OpenAI. Импорт SDK выполняется только при создании клиента."""

    _timeouts = ()

    def __init__(self, api_key: str, model: str):
        try:
            from openai import APITimeoutError, OpenAI
        except ImportError as error:
            raise RuntimeError(
                "Для OpenAIClient установите пакет 'openai'."
            ) from error

        self._timeouts = (APITimeoutError,)
        self._client = OpenAI(api_key=api_key, timeout=DEFAULT_TIMEOUTS.transport_seconds, max_retries=0)
        self._model = model

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        think: bool = False,
    ) -> str | ToolCallBatch:
        # Параметр think оставлен для совместимости общего интерфейса AIClient.
        schemas = self._build_tools(tools)
        response = call_once(
            lambda timeout: self._client.responses.create(
                model=self._model, input=messages, tools=schemas, timeout=timeout,
            ),
            self._timeouts,
        )

        calls = [
            ToolCall(
                tool_name=item.name,
                arguments=self._parse_arguments(item.arguments),
            )
            for item in response.output
            if getattr(item, "type", None) == "function_call"
        ]
        if calls:
            return ToolCallBatch(calls=calls)

        return response.output_text or ""

    @staticmethod
    def _build_tools(
        tools: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        if not tools:
            return []

        return [
            {
                "type": "function",
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
            }
            for tool in tools
        ]

    @staticmethod
    def _parse_arguments(arguments: str | dict[str, Any]) -> dict[str, Any]:
        parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
        if not isinstance(parsed, dict):
            raise ValueError("AI returned invalid tool arguments: expected an object.")
        return parsed
