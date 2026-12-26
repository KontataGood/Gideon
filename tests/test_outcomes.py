from dataclasses import asdict
from unittest.mock import Mock

import pytest

import main
from gideon.ai import ollama_client
from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.ai.transport import ProviderError, ProviderTimeout
from gideon.core import assistant
from gideon.core.event_type import EventType
from gideon.core.request_control import RequestControl
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def system(monkeypatch):
    ai, platform, confirm = Mock(), Mock(spec=FakePlatform), Mock(return_value=True)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")

    def build(provider):
        return assistant.Gideon(ai=provider, config=FakeConfig(), confirm_tool=confirm)

    return build, ai, platform, confirm


def batch(*names):
    return ToolCallBatch([ToolCall("open_application", {"application": name}) for name in names])


@pytest.mark.parametrize("failure, reason", [
    (ProviderTimeout("SECRET"), "provider_timeout"),
    (ProviderError("SECRET"), "provider_failure"),
])
def test_completed_tool_then_provider_failure(system, failure, reason):
    build, ai, platform, _ = system
    app = build(ai)
    ai.chat.side_effect = [batch("SECRET"), failure]
    reply, report = app.agent.process_result("SECRET")
    assert reply is None
    assert asdict(report) == dict(status="partial", reason=reason, completed=1, uncertain=0)
    assert ai.chat.call_count == 2
    platform.open_application.assert_called_once_with("SECRET")
    reply, report = app.agent.process_result("calculate 1+1")
    assert reply == "2" and report.status == "success" and report.completed == 1


def test_mid_batch_error_is_uncertain_and_no_retry(system, caplog):
    build, ai, platform, _ = system
    app = build(ai)
    ai.chat.return_value = batch("A", "B", "C")
    platform.open_application.side_effect = [None, RuntimeError("SECRET")]
    failures = []
    app.event_bus.subscribe(EventType.TOOL_FAILED, failures.append)
    _, report = app.agent.process_result("SECRET")
    assert asdict(report) == dict(status="uncertain", reason="tool_error", completed=1, uncertain=1)
    assert platform.open_application.call_count == 2
    assert "SECRET" not in repr(report) + caplog.text + repr(failures)
    ai.chat.assert_called_once()


def test_observer_failure_does_not_erase_completed_call(system):
    build, ai, platform, _ = system
    app = build(ai)
    app.event_bus.subscribe(EventType.TOOL_FINISHED, Mock(side_effect=RuntimeError("SECRET")))
    _, report = app.agent.process_result("open application Demo")
    assert report.status == "partial" and report.completed == 1 and not report.uncertain
    platform.open_application.assert_called_once()


def test_cancel_before_invocation_is_not_an_unknown_effect(system):
    build, ai, platform, _ = system
    app = build(ai)
    app.event_bus.subscribe(EventType.TOOL_STARTED, lambda _: app.agent.cancel_current())
    _, report = app.agent.process_result("open application Demo")
    assert asdict(report) == dict(status="failed", reason="cancelled", completed=0, uncertain=0)
    assert not platform.mock_calls


@pytest.mark.parametrize("cancel", [True, False])
def test_partial_when_stopped_between_calls(system, cancel):
    build, ai, platform, _ = system
    app = build(ai)
    ai.chat.return_value = batch("A", "B")
    clock = Mock(return_value=0)
    control = RequestControl(timeout=1, clock=clock)

    def interrupt(event):
        if cancel:
            control.cancel()
        else:
            clock.return_value = 1

    app.event_bus.subscribe(EventType.TOOL_FINISHED, interrupt)
    _, report = app.agent.process_result("test", control=control)
    assert report.reason == ("cancelled" if cancel else "deadline")
    assert report.status == "partial" and report.completed == 1
    platform.open_application.assert_called_once_with("A")


def test_denied_batch_has_no_completed_or_uncertain_calls(system):
    build, ai, platform, confirm = system
    ai.chat.return_value = batch("A", "B")
    confirm.side_effect = [True, False]
    _, report = build(ai).agent.process_result("test")
    assert asdict(report) == dict(status="failed", reason="denied", completed=0, uncertain=0)
    assert not platform.mock_calls


def test_cli_timeout_after_effect_reports_partial_without_replay(system, monkeypatch, capsys, caplog):
    build, _, platform, _ = system
    sdk = Mock()
    sdk.chat.side_effect = [
        {"message": {"tool_calls": [{"function": {
            "name": "open_application", "arguments": {"application": "SECRET"},
        }}]}},
        TimeoutError("SECRET"),
    ]
    monkeypatch.setattr(ollama_client, "Client", Mock(return_value=sdk))
    app = build(ollama_client.OllamaClient("fake"))
    monkeypatch.setattr(main, "Gideon", lambda: app)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    lines = iter(["test", "calculate 6+1", "exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    assert main.main() == 0
    output = capsys.readouterr().out
    assert "Завершено вызовов: 1" in output and "Gideon: 7" in output
    assert "SECRET" not in output + caplog.text
    assert sdk.chat.call_count == 2
    platform.open_application.assert_called_once_with("SECRET")


def test_failure_in_pure_calculator_has_no_uncertain_effect(system):
    build, ai, platform, _ = system
    reply, report = build(ai).agent.process_result("calculate 1/0")
    assert reply is None
    assert asdict(report) == dict(status="failed", reason="tool_error", completed=0, uncertain=0)
    assert not platform.mock_calls
