import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from gideon.ai import ollama_client
from gideon.ai.openai_client import OpenAIClient
from gideon.ai.transport import ProviderError, ProviderTimeout
from gideon.core.request_control import (
    RequestCancelled, RequestControl, RequestTimedOut, request_scope,
)


@pytest.fixture(params=["ollama", "openai"])
def endpoint(request, monkeypatch):
    send = Mock()
    if request.param == "ollama":
        sdk = Mock()
        sdk.chat = send
        factory = Mock(return_value=sdk)
        monkeypatch.setattr(ollama_client, "Client", factory)
        client = ollama_client.OllamaClient("fake")
        return client, send, factory, sdk.close
    sdk = SimpleNamespace(responses=SimpleNamespace(create=send))
    factory = Mock(return_value=sdk)
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(
        OpenAI=factory, APITimeoutError=FakeOpenAITimeout,
    ))
    client = OpenAIClient("synthetic", "fake")
    assert factory.call_args.kwargs["max_retries"] == 0
    return client, send, send, None


class FakeOpenAITimeout(Exception):
    pass


@pytest.mark.parametrize("remaining", [0.25, 500])
def test_provider_uses_remaining_budget_once(endpoint, remaining):
    client, send, options, close = endpoint
    send.side_effect = TimeoutError("SECRET")
    clock = Mock(return_value=0)
    with request_scope(RequestControl(timeout=600, clock=clock)):
        clock.return_value = 600 - remaining
        with pytest.raises(ProviderTimeout) as error:
            client.chat([])
    assert "SECRET" not in str(error.value)
    assert error.value.__context__ is None
    assert options.call_args.kwargs["timeout"] == min(remaining, 60)
    send.assert_called_once()
    if close is not None:
        close.assert_called_once()


def test_provider_specific_timeout(endpoint):
    client, send, _, close = endpoint
    send.side_effect = httpx.ReadTimeout("SECRET") if close else FakeOpenAITimeout("SECRET")
    with pytest.raises(ProviderTimeout):
        client.chat([])
    send.assert_called_once()


def test_default_bound_and_sanitized_failure(endpoint):
    client, send, options, _ = endpoint
    send.side_effect = ConnectionError("SECRET")
    with pytest.raises(ProviderError) as error:
        client.chat([])
    assert options.call_args.kwargs["timeout"] == 60
    assert "SECRET" not in str(error.value)
    assert error.value.__context__ is None
    send.assert_called_once()


@pytest.mark.parametrize("cancel", [False, True])
def test_stop_before_send(endpoint, cancel):
    client, send, _, _ = endpoint
    clock = Mock(return_value=0)
    control = RequestControl(timeout=1, clock=clock)
    with request_scope(control):
        if cancel:
            control.cancel()
        else:
            clock.return_value = 1
        with pytest.raises(RequestCancelled if cancel else RequestTimedOut):
            client.chat([])
    send.assert_not_called()


def test_ollama_sdk_timeout_reaches_mock_transport(monkeypatch):
    import ollama

    seen = []

    def respond(request):
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}})

    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setattr(ollama_client, "Client", lambda **kwargs: ollama.Client(
        transport=httpx.MockTransport(respond), trust_env=False, **kwargs,
    ))
    with request_scope(RequestControl(timeout=2, clock=lambda: 0)):
        assert ollama_client.OllamaClient("fake").chat([]) == "ok"
    assert seen == [{"connect": 2, "read": 2, "write": 2, "pool": 2}]


@pytest.mark.parametrize("late_failure", [True, False])
def test_cancel_during_transport_discards_late_result(endpoint, late_failure):
    client, send, _, _ = endpoint
    control = RequestControl()

    def respond(**kwargs):
        control.cancel()
        if late_failure:
            raise ConnectionError("SECRET")
        return object()

    send.side_effect = respond
    with request_scope(control), pytest.raises(RequestCancelled):
        client.chat([])
    send.assert_called_once()


def test_second_round_only_receives_remaining_time(endpoint):
    client, send, options, close = endpoint
    clock = Mock(return_value=3)
    response = {"message": {"content": "ok"}} if close else SimpleNamespace(output=[], output_text="ok")
    send.return_value = response
    with request_scope(RequestControl(timeout=7, clock=clock)):
        assert client.chat([]) == "ok"
        clock.return_value = 8
        assert client.chat([]) == "ok"
    assert [call.kwargs["timeout"] for call in options.call_args_list] == [7, 2]
