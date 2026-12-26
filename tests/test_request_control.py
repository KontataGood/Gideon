from unittest.mock import Mock

import pytest

import main
from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core import assistant
from gideon.core.event_type import EventType
from gideon.core.request_control import RequestCancelled, RequestControl, RequestTimedOut
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def rig(monkeypatch):
    ai, confirm, platform = Mock(), Mock(return_value=True), Mock(spec=FakePlatform)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")
    app = assistant.Gideon(ai=ai, config=FakeConfig(), confirm_tool=confirm)
    return app, ai, confirm, platform


@pytest.mark.parametrize("timeout", [True, -1, 0, float("nan"), float("inf"), "1"])
def test_timeout_must_be_finite_and_positive(timeout):
    with pytest.raises(ValueError):
        RequestControl(timeout=timeout)


def test_pre_cancelled_never_enters_context(rig):
    app, ai, _, _ = rig
    before = app.context.get_messages()
    control = RequestControl()
    control.cancel()
    with pytest.raises(RequestCancelled):
        app.agent.process("test", control=control)
    assert app.context.get_messages() == before
    ai.chat.assert_not_called()
    assert app.agent.process("calculate 3+4") == "7"


def test_deadline_during_ai_response(rig):
    app, ai, confirm, platform = rig
    clock = Mock(return_value=0)
    control = RequestControl(timeout=3, clock=clock)

    def respond(**kwargs):
        clock.return_value = 3
        return ToolCallBatch([ToolCall("open_application", {"application": "Demo"})])

    ai.chat.side_effect = respond
    with pytest.raises(RequestTimedOut):
        app.agent.process("test", control=control)
    confirm.assert_not_called()
    assert not platform.mock_calls


def test_cancel_during_consent_prevents_next_prompt(rig):
    app, ai, confirm, platform = rig
    control = RequestControl()
    ai.chat.return_value = ToolCallBatch([
        ToolCall("open_application", {"application": name}) for name in ("A", "B")
    ])

    def approve(*args):
        control.cancel()
        return True

    confirm.side_effect = approve
    with pytest.raises(RequestCancelled):
        app.agent.process("test", control=control)
    confirm.assert_called_once()
    assert not platform.mock_calls


@pytest.mark.parametrize("event, count", [
    (EventType.TOOL_STARTED, 0), (EventType.TOOL_FINISHED, 1),
])
def test_stop_between_steps_never_retries(rig, event, count):
    app, ai, _, platform = rig
    app.start()
    app.event_bus.subscribe(event, lambda _: app.stop())
    ai.chat.return_value = ToolCallBatch([
        ToolCall("open_application", {"application": name}) for name in ("A", "B")
    ])
    with pytest.raises(RequestCancelled):
        app.agent.process("test")
    assert platform.open_application.call_count == count
    assert not app.running
    ai.chat.assert_called_once()


def test_deadline_before_direct_effect(rig):
    app, _, _, platform = rig
    clock = Mock(return_value=1)
    control = RequestControl(timeout=1, clock=clock)
    app.event_bus.subscribe(EventType.TOOL_STARTED, lambda _: setattr(clock, "return_value", 2))
    with pytest.raises(RequestTimedOut):
        app.agent.process("open application Demo", control=control)
    assert not platform.mock_calls


def test_cli_stop_during_model_response(rig, monkeypatch, capsys):
    app, ai, _, _ = rig

    def respond(**kwargs):
        app.stop()
        return "late response"

    ai.chat.side_effect = respond
    monkeypatch.setattr(main, "Gideon", lambda: app)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _: "test")
    assert main.main() == 0
    output = capsys.readouterr().out
    assert "отменён" in output and "late response" not in output


def test_reentrant_request_does_not_replace_active_control(rig):
    app, ai, _, _ = rig

    def respond(**kwargs):
        with pytest.raises(RuntimeError, match="already using"):
            app.agent.process("nested")
        app.agent.cancel_current()
        return "late"

    ai.chat.side_effect = respond
    with pytest.raises(RequestCancelled):
        app.agent.process("outer")
    assert "nested" not in repr(app.context.get_messages())
    assert app.agent.process("calculate 1+1") == "2"


def test_timeout_after_first_action_stops_second(rig):
    app, ai, _, platform = rig
    clock = Mock(return_value=1)
    control = RequestControl(timeout=2, clock=clock)
    ai.chat.return_value = ToolCallBatch([
        ToolCall("open_application", {"application": name}) for name in ("A", "B")
    ])
    app.event_bus.subscribe(EventType.TOOL_FINISHED, lambda _: setattr(clock, "return_value", 3))
    with pytest.raises(RequestTimedOut):
        app.agent.process("test", control=control)
    platform.open_application.assert_called_once_with("A")
    ai.chat.assert_called_once()
