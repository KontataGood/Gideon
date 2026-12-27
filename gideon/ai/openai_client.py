import json
from typing import Any

from gideon.config.timeouts import DEFAULT_TIMEOUTS
from gideon.ai.async_transport import run_queued_call
from gideon.ai.client import AIClient
from gideon.ai.transport import call_once
from gideon.ai.tool_call import ToolCall, ToolCallBatch


class OpenAIClient(AIClient):
    """Клиент OpenAI. Импорт SDK выполняется только при создании клиента."""

    _timeouts = ()
    _factory = None

    def __init__(self, api_key: str, model: str, *, queued: bool = False):
        if type(queued) is not bool:
            raise ValueError("Expected a boolean queued option.")
        try:
            from openai import APITimeoutError
            if queued:
                from openai import AsyncOpenAI
            else:
                from openai import OpenAI
        except ImportError as error:
            raise RuntimeError(
                "Для OpenAIClient установите пакет 'openai'."
            ) from error

        self._timeouts = (APITimeoutError,)
        if queued:
            self._factory = lambda timeout: AsyncOpenAI(
                api_key=api_key, timeout=timeout, max_retries=0,
            )
        else:
            self._client = OpenAI(
                api_key=api_key, timeout=DEFAULT_TIMEOUTS.transport_seconds, max_retries=0,
            )
        self._model = model

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        think: bool = False,
    ) -> str | ToolCallBatch:
        # Параметр think оставлен для совместимости общего интерфейса AIClient.
        schemas = self._build_tools(tools)
        inputs = messages if self._factory is None else self._inputs(messages)
        if self._factory is None:
            response = call_once(
                lambda timeout: self._client.responses.create(
                    model=self._model, input=inputs, tools=schemas, timeout=timeout,
                ),
                self._timeouts,
            )
        else:
            async def send(client):
                try:
                    return await client.responses.create(
                        model=self._model, input=inputs, tools=schemas,
                    )
                except self._timeouts:
                    raise TimeoutError() from None

            response = run_queued_call(self._factory, send)

        calls = []
        seen = {item.get("call_id") for item in inputs if self._factory is not None
                and item.get("type") == "function_call"}

        for item in response.output:
            if getattr(item, "type", None) != "function_call":
                continue
            uid = None
            if self._factory is not None:
                uid = getattr(item, "call_id", None)
                if type(uid) is not str or not uid.strip() or len(uid) > 256 or uid in seen:
                    raise ValueError("Invalid or duplicate function call ID.")
                seen.add(uid)
            calls.append(ToolCall(item.name, self._parse_arguments(item.arguments), uid))
        if calls:
            return ToolCallBatch(calls=calls)

        return response.output_text or ""

    @staticmethod
    def _inputs(messages):
        items = []
        pending = []
        seen = set()
        for message in messages:
            if message.get("role") == "tool":
                if not pending or pending[0][0] != message.get("tool_name"):
                    raise ValueError("Unmatched tool output.")
                _, uid = pending.pop(0)
                items.append({"type": "function_call_output", "call_id": uid,
                              "output": message["content"]})
            elif pending:
                raise ValueError("Missing tool output.")
            elif message.get("role") == "assistant" and message.get("tool_calls"):
                for call in message["tool_calls"]:
                    fn = call["function"]
                    uid = call.get("id")
                    if type(uid) is not str or not uid.strip() or len(uid) > 256 or uid in seen:
                        raise ValueError("Invalid function call history.")
                    seen.add(uid)
                    pending.append((fn["name"], uid))
                    items.append({"type": "function_call", "call_id": uid,
                                  "name": fn["name"], "arguments": json.dumps(fn["arguments"])})
            else:
                items.append(message)
        if pending:
            raise ValueError("Missing tool output.")
        return items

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
            for tool in (entry.get("function", entry) for entry in tools)
        ]

    @staticmethod
    def _parse_arguments(arguments: str | dict[str, Any]) -> dict[str, Any]:
        parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
        if not isinstance(parsed, dict):
            raise ValueError("AI returned invalid tool arguments: expected an object.")
        return parsed
