"""Explicit CI suite requiring the official SDK. No live endpoint or credentials."""

import json
import socket

import httpx
import openai
import pytest

from gideon.ai.context import ContextManager
from gideon.ai.openai_client import OpenAIClient
from gideon.ai.tool_call import ToolCallBatch
from gideon.ai.transport import ProviderTimeout
from gideon.core.request_control import RequestControl, request_scope


@pytest.mark.parametrize("timeout", [False, True])
def test_official_async_responses(monkeypatch, timeout):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    for key in ("OPENAI_API_KEY", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)

    sent, closed = [], []

    async def intercept(request):
        assert request.method == "POST"
        assert str(request.url) == "https://mock.invalid/v1/responses"
        assert request.headers["authorization"] == "Bearer synthetic"
        sent.append(json.loads(request.content))
        if timeout:
            raise httpx.ReadTimeout("synthetic", request=request)
        output = [{
            "type": "function_call", "id": "fc_1", "name": "calculator",
            "arguments": '{"expression":"2+2"}', "call_id": "call_1",
        }] if len(sent) == 1 else [{
            "type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "done", "annotations": []}],
        }]
        return httpx.Response(200, json={
            "object": "response", "id": f"resp_{len(sent)}", "created_at": 1,
            "status": "completed", "model": "fake", "output": output,
        })

    class Local(httpx.MockTransport):
        async def aclose(self):
            closed.append(self)
            await super().aclose()

    official = openai.AsyncOpenAI

    def factory(**kwargs):
        assert kwargs["max_retries"] == 0
        assert 0 < kwargs["timeout"] <= 5
        return official(**kwargs, base_url="https://mock.invalid/v1",
                        http_client=httpx.AsyncClient(transport=Local(intercept), trust_env=False))

    monkeypatch.setattr(openai, "AsyncOpenAI", factory)
    client = OpenAIClient("synthetic", "fake", queued=True)
    context = ContextManager("synthetic")
    context.add_user_message("test")
    schema = {"name": "calculator", "description": "test", "parameters": {"type": "object"}}
    with request_scope(RequestControl(timeout=5)):
        if timeout:
            with pytest.raises(ProviderTimeout):
                client.chat(context.get_messages())
        else:
            batch = client.chat(context.get_messages(), [{"type": "function", "function": schema}])
            assert isinstance(batch, ToolCallBatch)
            assert batch.calls[0].arguments == {"expression": "2+2"}
            context.add_tool_calls(batch.calls)
            context.add_tool_result("calculator", "4")
            assert client.chat(context.get_messages()) == "done"
            assert sent[0]["tools"] == [{"type": "function", **schema}]
            call, result = sent[1]["input"][-2:]
            assert call["type"] == "function_call" and call["call_id"] == "call_1"
            assert result == {"type": "function_call_output", "call_id": "call_1", "output": "4"}
    assert len(sent) == len(closed) == len(set(closed)) == (1 if timeout else 2)
