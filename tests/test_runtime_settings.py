import json
from unittest.mock import Mock

import pytest

from gideon.ai import ollama_client
from gideon.config.manager import ConfigManager
from gideon.core import assistant
from gideon.core.request_control import RequestControl, transport_timeout
from tests.test_assistant import FakePlatform


@pytest.fixture
def build(tmp_path, monkeypatch):
    platform = Mock(return_value=FakePlatform())
    monkeypatch.setattr(assistant.PlatformFactory, "create", platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")

    def create(data, provider):
        path = tmp_path / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return assistant.Gideon(ai=provider, config=ConfigManager(path))

    return create, platform


@pytest.mark.parametrize("timeouts", [
    [], False, "SECRET", {"request_seconds": True}, {"request_seconds": 0},
    {"request_seconds": -1}, {"request_seconds": 3601}, {"request_seconds": 10**400},
    {"request_seconds": float("nan")}, {"transport_seconds": None},
    {"transport_seconds": 61}, {"transport_seconds": "SECRET"},
    {"transport_seconds": float("inf")}, {"transport_seconds": -1},
    {"transport_second": 1},
])
def test_invalid_settings_rejected_before_platform(build, timeouts):
    create, platform = build
    with pytest.raises(ValueError, match="timeouts") as error:
        create({"timeouts": timeouts}, Mock())
    assert "SECRET" not in str(error.value)
    platform.assert_not_called()


@pytest.mark.parametrize("data, expected", [
    ({}, 60), ({"timeouts": {}}, 60),
    ({"timeouts": {"request_seconds": None}}, 60),
    ({"timeouts": {"transport_seconds": 0.5}}, 0.5),
])
def test_default_and_overridden_transport(build, data, expected, monkeypatch):
    create, _ = build
    sdk = Mock()
    sdk.chat.return_value = {"message": {"content": "ok"}}
    factory = Mock(return_value=sdk)
    monkeypatch.setattr(ollama_client, "Client", factory)
    app = create(data, ollama_client.OllamaClient("fake"))
    assert app.agent.process("test") == "ok"
    assert factory.call_args.kwargs["timeout"] == expected
    assert transport_timeout(60) == 60


def test_shorter_explicit_deadline_wins(build):
    create, _ = build
    ai = Mock()
    seen = []
    ai.chat.side_effect = lambda **kw: seen.append(transport_timeout(60)) or "ok"
    app = create({"timeouts": {"request_seconds": 10, "transport_seconds": 4}}, ai)
    app.agent.process("test", control=RequestControl(timeout=1, clock=lambda: 0))
    assert seen == [1]


def test_explicit_control_cannot_extend_configured_deadline(build, monkeypatch):
    from gideon.core import request_control

    create, _ = build
    clock = Mock(return_value=10)
    monkeypatch.setattr(request_control, "monotonic", clock)
    ai = Mock()

    def chat(**kwargs):
        assert transport_timeout(60) == 2
        clock.return_value = 12
        return "late"

    ai.chat.side_effect = chat
    app = create({"timeouts": {"request_seconds": 2}}, ai)
    reply, outcome = app.agent.process_result("test", control=RequestControl())
    assert reply is None and outcome.reason == "deadline"
    assert transport_timeout(60) == 60


def test_nested_agents_restore_each_budget_and_keep_histories_separate(build):
    create, _ = build
    first_ai, second_ai = Mock(), Mock()
    first = create({"timeouts": {"transport_seconds": 5}}, first_ai)
    second = create({"timeouts": {"transport_seconds": 2}}, second_ai)
    seen = []

    def nested(**kwargs):
        seen.append(transport_timeout(60))
        return "second reply"

    def outer(**kwargs):
        seen.append(transport_timeout(60))
        second.agent.process("second prompt")
        seen.append(transport_timeout(60))
        return "first reply"

    first_ai.chat.side_effect = outer
    second_ai.chat.side_effect = nested
    first.agent.process("first prompt")
    assert seen == [5, 2, 5]
    assert "second prompt" not in repr(first.context.get_messages())
    assert "first prompt" not in repr(second.context.get_messages())
    assert transport_timeout(60) == 60
