from dataclasses import replace
from unittest.mock import Mock

import pytest

from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core import assistant
from gideon.core.event_type import EventType
from gideon.permissions import LocalPermissions, Operation, Origin, Scope, ToolName
from gideon.tools.executor import ToolPermissionDenied
from tests.test_assistant import FakeConfig, FakePlatform


APP = Scope(Origin.DIRECT, ToolName.APPLICATION, Operation.OPEN, "Demo")
STOP = Scope(Origin.AI, ToolName.PROCESS, Operation.STOP, "Demo")


@pytest.fixture
def rig(monkeypatch):
    platform = Mock(spec=FakePlatform)
    ai = Mock()
    confirm = Mock(return_value=True)
    manager = LocalPermissions()
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")

    def create(callback=confirm):
        return assistant.Gideon(
            ai=ai, config=FakeConfig(), confirm_tool=callback, permissions=manager,
        )

    return create, platform, ai, confirm, manager


def test_missing_grant_and_missing_confirmation(rig):
    create, platform, _, confirm, manager = rig
    with pytest.raises(ToolPermissionDenied):
        create().agent.process("open application Demo")
    confirm.assert_not_called()
    manager.grant(APP, 10)
    with pytest.raises(ToolPermissionDenied):
        create(None).agent.process("open application Demo")
    assert not platform.mock_calls


def test_model_cannot_borrow_direct_or_create_grants(rig):
    create, platform, ai, confirm, manager = rig
    manager.grant(APP, 10)
    ai.chat.side_effect = [
        ToolCallBatch([ToolCall("open_application", {"application": "Demo"})]),
        ToolCallBatch([ToolCall("grant", {"scope": "*"})]),
    ]
    app = create()
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("test")
    with pytest.raises(ValueError, match="not registered"):
        app.agent.process("test")
    assert not platform.mock_calls
    confirm.assert_not_called()
    assert "Demo" not in repr(app.context.get_messages())


@pytest.mark.parametrize("text", ["open https://example.invalid", "open application *"])
def test_unsupported_scopes_are_closed(rig, text):
    create, platform, _, confirm, _ = rig
    with pytest.raises(ToolPermissionDenied):
        create().agent.process(text)
    assert not platform.mock_calls
    confirm.assert_not_called()


def test_direct_and_safe_routes(rig):
    create, platform, ai, confirm, manager = rig
    app = create()
    assert app.agent.process("calculate 2+2") == "4"
    manager.grant(APP, 10)
    app.agent.process("open application Demo")
    confirm.assert_called_once_with("direct", "open_application", {"application": "Demo"})
    platform.open_application.assert_called_once_with("Demo")
    ai.chat.assert_not_called()


@pytest.mark.parametrize("event, expected", [
    (EventType.TOOL_STARTED, 0), (EventType.TOOL_FINISHED, 1),
])
def test_revoke_during_batch(rig, event, expected):
    create, platform, ai, confirm, manager = rig
    app = create()
    manager.grant(STOP, 10)
    app.event_bus.subscribe(event, lambda _: manager.revoke(STOP))
    ai.chat.return_value = ToolCallBatch([
        ToolCall("process", {"action": "stop", "process": "Demo"}) for _ in range(2)
    ])
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("test")
    assert confirm.call_count == 2
    assert platform.stop_process.call_count == expected


def test_revocation_during_later_confirmation_prevents_first_action(rig):
    create, platform, _, confirm, manager = rig
    app = create()
    first = replace(APP, origin=Origin.AI)
    second = replace(first, resource="Second")
    for scope in (first, second):
        manager.grant(scope, 10)

    def revoke_first(source, name, args):
        if args["application"] == "Second":
            manager.revoke(first)
        return True

    confirm.side_effect = revoke_first
    with pytest.raises(ToolPermissionDenied):
        app.tool_executor.execute_ai_batch([
            ("open_application", {"application": name}) for name in ("Demo", "Second")
        ])
    assert confirm.call_count == 2
    assert not platform.mock_calls


def test_process_check_still_needs_callback_and_exact_action(rig):
    create, platform, _, confirm, manager = rig
    scope = Scope(Origin.DIRECT, ToolName.PROCESS, Operation.CHECK, "Demo")
    manager.grant(scope, 10)
    with pytest.raises(ToolPermissionDenied):
        create(None).tool_executor.execute("process", action="check", process="Demo")
    with pytest.raises(ToolPermissionDenied):
        create().tool_executor.execute("process", action="stop", process="Demo")
    confirm.assert_not_called()
    assert not platform.mock_calls
    create().tool_executor.execute("process", action="check", process="Demo")
    platform.is_process_running.assert_called_once_with("Demo")


def test_callback_cannot_replace_confirmed_resource(rig):
    create, platform, _, confirm, manager = rig
    manager.grant(APP, 10)

    def mutate_preview(source, name, args):
        args["application"] = "Other"
        return True

    confirm.side_effect = mutate_preview
    create().agent.process("open application Demo")
    platform.open_application.assert_called_once_with("Demo")
