from unittest.mock import Mock

import pytest

import main
from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core import assistant
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def rig(monkeypatch):
    platform = Mock(spec=FakePlatform)
    ai = Mock()
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")
    return platform, ai, assistant.Gideon(ai=ai, config=FakeConfig())


@pytest.mark.parametrize("text", ["open application Fake", "открой https://example.invalid"])
def test_direct_route_requires_permission(rig, text):
    platform, ai, app = rig
    with pytest.raises(PermissionError):
        app.agent.process(text)
    assert not platform.mock_calls
    ai.chat.assert_not_called()


@pytest.mark.parametrize("action", ["check", "stop"])
def test_executor_requires_permission_even_without_agent(rig, action):
    platform, _, app = rig
    with pytest.raises(PermissionError):
        app.tool_executor.execute("process", action=action, process="Fake")
    assert not platform.mock_calls


@pytest.mark.parametrize("second, error", [
    (ToolCall("unknown", {}), ValueError),
    (ToolCall("calculator", {"expression": 1}), TypeError),
    (ToolCall("process", {"action": "stop", "process": "Fake"}), PermissionError),
    (ToolCall("open_url", {"url": "https://example.invalid", "approved": True}), ValueError),
])
def test_batch_rejected_before_first_event(rig, second, error):
    platform, ai, app = rig
    events = []
    app.event_bus.subscribe_all(events.append)
    ai.chat.side_effect = [ToolCallBatch([ToolCall("calculator", {"expression": "2+2"}), second]), "done"]
    with pytest.raises(error):
        app.agent.process("test")
    assert not events
    assert not platform.mock_calls
    assert app.context.get_messages()[-1]["role"] == "user"


@pytest.mark.parametrize("answer", [False, None, "yes", 1])
def test_only_explicit_boolean_true_allows_execution(rig, answer):
    platform, ai, _ = rig
    confirm = Mock(return_value=answer)
    app = assistant.Gideon(ai=ai, config=FakeConfig(), confirm_tool=confirm)
    with pytest.raises(PermissionError):
        app.agent.process("open application Fake")
    confirm.assert_called_once_with("direct", "open_application", {"application": "Fake"})
    assert not platform.mock_calls


def test_batch_denial_cancels_earlier_approval(rig):
    platform, ai, _ = rig
    confirm = Mock(side_effect=[True, False])
    app = assistant.Gideon(ai=ai, config=FakeConfig(), confirm_tool=confirm)
    ai.chat.side_effect = [ToolCallBatch([
        ToolCall("open_application", {"application": name}) for name in ("A", "B")
    ]), "done"]
    with pytest.raises(PermissionError):
        app.agent.process("test")
    assert confirm.call_count == 2
    assert not platform.mock_calls


def test_confirmed_arguments_are_isolated_and_consent_is_not_cached(rig):
    platform, ai, _ = rig
    args = {"application": "A"}
    seen = []

    def confirm(source, name, preview):
        seen.append((source, name, preview.copy()))
        args["application"] = "B"
        preview["application"] = "C"
        return len(seen) == 1

    app = assistant.Gideon(ai=ai, config=FakeConfig(), confirm_tool=confirm)
    ai.chat.side_effect = [ToolCallBatch([ToolCall("open_application", args)]), "done"]
    assert app.agent.process("test") == "done"
    assert seen == [("ai", "open_application", {"application": "A"})]
    with pytest.raises(PermissionError):
        app.agent.process("open application A")
    platform.open_application.assert_called_once_with("A")


def test_cli_denial_continues_to_safe_route(rig, monkeypatch, capsys):
    platform, ai, app = rig
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    monkeypatch.setattr(main, "Gideon", lambda: app)
    inputs = iter(["open application Fake", "calculate 2+2", "quit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
    assert main.main() == 0
    output = capsys.readouterr().out
    assert "подтвержден" in output
    assert "Gideon: 4" in output
    assert not platform.mock_calls
    ai.chat.assert_not_called()


def test_late_invalid_schema_prevents_even_confirmation(rig):
    platform, ai, _ = rig
    confirm = Mock(return_value=True)
    app = assistant.Gideon(ai=ai, config=FakeConfig(), confirm_tool=confirm)
    ai.chat.return_value = ToolCallBatch([
        ToolCall("open_application", {"application": "Fake"}),
        ToolCall("process", {"action": "invalid", "process": "Fake"}),
    ])
    with pytest.raises(ValueError):
        app.agent.process("test")
    confirm.assert_not_called()
    assert not platform.mock_calls


def test_untrusted_tool_cannot_claim_calculator_exemption():
    from gideon.tools.executor import ToolExecutor
    from gideon.tools.registry import ToolRegistry

    tool = Mock()
    tool.name = "calculator"
    tool.parameters = {"type": "object"}
    registry = ToolRegistry()
    registry.register(tool)
    with pytest.raises(PermissionError):
        ToolExecutor(registry, Mock()).execute("calculator")
    tool.execute.assert_not_called()


def test_legacy_executor_cannot_run_system_calls():
    from tests.test_agent import FakeToolExecutor, create_agent
    from gideon.ai.context import ContextManager

    ai = Mock()
    ai.chat.side_effect = [ToolCallBatch([
        ToolCall("open_application", {"application": "Fake"}),
    ]), "done"]
    executor = FakeToolExecutor({"open_application": "done"})
    agent = create_agent(ai, executor, ContextManager(system_prompt="Test"))
    with pytest.raises(PermissionError):
        agent.process("test")
    assert executor.executed == []
