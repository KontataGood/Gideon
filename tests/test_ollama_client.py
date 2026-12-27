import pytest

from gideon.ai.ollama_client import OllamaClient
from gideon.ai.tool_call import ToolCall, ToolCallBatch


class FakeOllamaClient:
    """Подмена настоящего клиента Ollama для тестов."""

    response = None
    last_request = None

    def __init__(self, host, *, timeout, follow_redirects):
        self.host = host

    def close(self):
        self.host = None

    def chat(self, **kwargs):
        FakeOllamaClient.last_request = kwargs
        return FakeOllamaClient.response


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(
        "gideon.ai.ollama_client.Client",
        FakeOllamaClient,
    )

    return OllamaClient(
        model="qwen3:4b",
        host="http://localhost:11434",
    )


def test_returns_text_response(client):
    FakeOllamaClient.response = {
        "message": {
            "content": "Привет! Я Gideon.",
        }
    }

    result = client.chat(
        messages=[{"role": "user", "content": "Привет"}]
    )

    assert result == "Привет! Я Gideon."


def test_returns_tool_call_batch(client):
    FakeOllamaClient.response = {
        "message": {
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "calculator",
                        "arguments": {"expression": "2 + 2"},
                    }
                }
            ],
        }
    }

    result = client.chat(
        messages=[{"role": "user", "content": "Посчитай 2 + 2"}],
        tools=[{"type": "function"}],
        think=True,
    )

    assert isinstance(result, ToolCallBatch)
    assert result.calls == [
        ToolCall(
            tool_name="calculator",
            arguments={"expression": "2 + 2"},
        )
    ]

    request = FakeOllamaClient.last_request
    assert request["model"] == "qwen3:4b"
    assert request["think"] is True
    assert request["tools"] == [{"type": "function"}]


def test_rejects_invalid_tool_arguments(client):
    FakeOllamaClient.response = {
        "message": {
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "calculator",
                        "arguments": "not-a-dictionary",
                    }
                }
            ],
        }
    }

    with pytest.raises(ValueError, match="invalid arguments"):
        client.chat(
            messages=[{"role": "user", "content": "Посчитай"}]
        )


def test_returns_empty_string_when_content_is_missing(client):
    FakeOllamaClient.response = {
        "message": {}
    }

    result = client.chat(
        messages=[{"role": "user", "content": "Привет"}]
    )

    assert result == ""

def test_queued_mode_requires_explicit_boolean():
    with pytest.raises(ValueError, match="boolean"):
        OllamaClient("synthetic", queued="false")


def test_queued_mode_without_request_does_not_open_client(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    import ollama

    factory = Mock()
    monkeypatch.setattr(ollama, "AsyncClient", factory)
    client = OllamaClient("synthetic", queued=True)
    with pytest.raises(RuntimeError, match="request"):
        client.chat([])
    factory.assert_not_called()
