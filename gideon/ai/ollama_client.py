from contextlib import closing
from typing import Any

import httpx

from gideon.ai.transport import call_once

from gideon.ai.client import AIClient
from gideon.ai.tool_call import ToolCall, ToolCallBatch


# Kept patchable for tests; the SDK itself is imported only when needed.
Client = None


class OllamaClient(AIClient):

    def __init__(
        self,
        model: str,
        host: str = "http://localhost:11434",
    ):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Ollama model name must be a non-empty string.")
        if not isinstance(host, str) or not host.strip():
            raise ValueError("Ollama host must be a non-empty string.")

        client_class = Client
        if client_class is None:
            try:
                from ollama import Client as client_class
            except ImportError as error:
                raise RuntimeError(
                    "Ollama support is unavailable. Install dependencies with "
                    "'pip install -r requirements.txt'."
                ) from error

        self._model = model.strip()
        self._client_class = client_class
        self._host = host.strip()

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        think: bool = False,
    ) -> str | ToolCallBatch:
        def send(timeout):
            # Ollama accepts a timeout on the client, not on chat().
            with closing(self._client_class(
                host=self._host, timeout=timeout, follow_redirects=False,
            )) as client:
                return client.chat(
                    model=self._model, messages=messages, tools=tools or [], think=think,
                )

        response = call_once(send, (httpx.TimeoutException,))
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