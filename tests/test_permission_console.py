from unittest.mock import Mock

import pytest

from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core import assistant
from gideon.permission_console import PermissionConsole
from gideon.permissions import LocalPermissions
from gideon.tools.executor import ToolPermissionDenied
from tests.test_assistant import FakeConfig, FakePlatform


GRANT = "grant direct open_application open 30 Demo App"
REVOKE = "revoke direct open_application open Demo App"


@pytest.fixture
def rig(monkeypatch):
    platform, ai = Mock(spec=FakePlatform), Mock()
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")
    clock = Mock(return_value=100)
    manager = LocalPermissions(clock=clock)
    ask = Mock()
    console = PermissionConsole(manager, ask)
    app = assistant.Gideon(ai=ai, config=FakeConfig(), permissions=manager,
                           confirm_tool=console.confirm)
    return console, ask, app, platform, ai, clock


def approve(prompt):
    return prompt.split()[-1]


def test_grant_list_confirm_revoke(rig):
    console, ask, app, platform, ai, _ = rig
    ask.side_effect = [GRANT, "yes"]
    assert console.manage_once() == "denied"
    # The fake view echoes only a fresh challenge presented to it.
    def respond(prompt):
        return GRANT if prompt.startswith("permissions>") else approve(prompt)
    ask.side_effect = respond
    assert console.manage_once() == "granted"
    ask.side_effect = ["list"]
    assert console.manage_once() == "direct open_application open 'Demo App' 30s"
    ask.side_effect = approve
    app.agent.process("open application Demo App")
    platform.open_application.assert_called_once_with("Demo App")
    ask.side_effect = [REVOKE]
    assert console.manage_once() == "revoked"
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("open application Demo App")
    assert platform.open_application.call_count == 1
    ai.chat.assert_not_called()


@pytest.mark.parametrize("command", [
    "grant * process check 1 Demo", "grant direct process stop 0 Demo",
    "grant ai process stop 301 Demo", "grant direct process stop 20 *",
    "grant ai process check 2 ../Demo", "grant ai open_url open 2 Demo",
    "grant direct process stop 1 Demo\nlist", "grant ai process stop 1 -Demo",
    "grant direct process stop forever Demo", "grant direct process stop 5 Demo;other",
    "anything", "", "grant direct process stop 9 " + "x" * 500,
])
def test_bad_commands_never_prompt_for_grant(rig, command):
    console, ask, *_ = rig
    ask.side_effect = [command, "list"]
    assert console.manage_once() == "invalid"
    assert console.manage_once() == "empty"


def test_model_prompt_is_never_an_admin_command(rig):
    console, ask, app, platform, ai, _ = rig
    ai.chat.return_value = "granted"
    assert app.agent.process(GRANT) == "granted"
    ask.assert_not_called()
    ask.side_effect = ["list"]
    assert console.manage_once() == "empty"
    assert not platform.mock_calls


def test_stop_requires_fresh_exact_consent(rig):
    console, ask, app, platform, ai, _ = rig
    responses = []
    def respond(prompt):
        if prompt.startswith("permissions>"):
            return "grant ai process stop 10 Demo"
        assert "ai process stop 'Demo'" in prompt
        responses.append(approve(prompt))
        return responses[0]
    ask.side_effect = respond
    assert console.manage_once() == "granted"
    ai.chat.return_value = ToolCallBatch([ToolCall("process", {"action": "stop", "process": "Demo"})])
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("test")
    assert len(responses) == 2 and responses[0] != responses[1]
    assert not platform.mock_calls
    assert responses[0] not in repr(app.context.get_messages())


def test_channel_loss_and_expiry(rig):
    console, ask, app, platform, _, clock = rig
    ask.side_effect = [GRANT, EOFError()]
    assert console.manage_once() == "denied"
    ask.side_effect = lambda p: GRANT if p.startswith("permissions>") else approve(p)
    assert console.manage_once() == "granted"
    ask.side_effect = EOFError()
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("open application Demo App")
    clock.return_value = 130
    ask.side_effect = ["list"]
    assert console.manage_once() == "empty"
    assert not platform.mock_calls


def test_late_approval_is_rejected(rig, monkeypatch):
    console, ask, *_ = rig
    monkeypatch.setattr("gideon.permission_console.monotonic", Mock(side_effect=[0, 30]))
    ask.side_effect = lambda p: GRANT if p.startswith("permissions>") else approve(p)
    assert console.manage_once() == "denied"
    ask.side_effect = ["list"]
    assert console.manage_once() == "empty"


def test_nested_command_is_not_dispatched(rig):
    console, ask, *_ = rig

    def respond(prompt):
        if prompt.startswith("permissions>"):
            return GRANT
        assert console.manage_once() == "busy"
        return ""

    ask.side_effect = respond
    assert console.manage_once() == "denied"


def test_expire_while_waiting_for_operation_confirmation(rig):
    console, ask, app, platform, _, clock = rig
    ask.side_effect = lambda p: GRANT if p.startswith("permissions>") else approve(p)
    assert console.manage_once() == "granted"

    def respond(prompt):
        clock.return_value += 31
        return approve(prompt)

    ask.side_effect = respond
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("open application Demo App")
    assert not platform.mock_calls
