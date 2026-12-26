import json
from unittest.mock import Mock

import pytest

from gideon.core import assistant
from gideon.core.event_type import EventType
from gideon.journal import Action, DecisionJournal, Reason
from gideon.permissions import LocalPermissions, Operation, Origin, Scope, ToolName
from gideon.tools.executor import ToolPermissionDenied
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.mark.parametrize("capacity", [True, 0, -1, 1025, 1.5, None])
def test_bounded_capacity(capacity):
    with pytest.raises(ValueError):
        DecisionJournal(capacity)


def test_snapshot_retention_and_clear():
    journal = DecisionJournal(2)
    journal.record(Action.APPLICATION, Reason.CONFIRMED)
    journal.record(Action.STOP, Reason.DENIED)
    journal.record(Action.CHECK, Reason.CONFIRMED)
    snapshot = json.loads(journal.export())
    assert [r["action"] for r in snapshot] == ["process.stop", "process.check"]
    assert [r["decision"] for r in snapshot] == ["deny", "allow"]
    assert all(set(r) == {"decision", "reason", "action", "time"} for r in snapshot)
    assert all(r["time"].endswith("+00:00") for r in snapshot)
    journal.clear()
    assert json.loads(journal.export()) == []
    assert len(snapshot) == 2


@pytest.mark.parametrize("action, reason", [
    ("raw-token", Reason.CONFIRMED), (Action.URL, "file contents"),
])
def test_no_free_text(action, reason):
    journal = DecisionJournal()
    with pytest.raises(TypeError):
        journal.record(action, reason)
    assert journal.export() == "[]"


@pytest.fixture
def rig(monkeypatch):
    platform = Mock(spec=FakePlatform)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")
    def create(confirm=None, manager=None):
        return assistant.Gideon(ai=Mock(), config=FakeConfig(),
                                confirm_tool=confirm, permissions=manager)
    return create, platform


def test_default_deny_never_retains_url(rig):
    create, platform = rig
    app = create()
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("open https://example.invalid/private?token=SECRET")
    data = app.tool_executor.journal.export()
    assert "SECRET" not in data and "example.invalid" not in data
    assert json.loads(data)[0]["reason"] == "no_confirmation"
    assert not platform.mock_calls


@pytest.mark.parametrize("failure", ["exception", "false", "none"])
def test_no_effect_on_journal_failure(rig, monkeypatch, failure, caplog):
    create, platform = rig
    app = create(lambda *_: True)
    record = Mock(return_value=False if failure == "false" else None)
    if failure == "exception":
        record.side_effect = OSError("SECRET")
    monkeypatch.setattr(app.tool_executor.journal, "record", record)
    with pytest.raises(ToolPermissionDenied, match="journal") as error:
        app.agent.process("open application Demo")
    assert not platform.mock_calls
    assert "SECRET" not in str(error.value) + caplog.text
    assert app.agent.process("calculate 1+2") == "3"


def test_revoke_after_preparation(rig):
    create, platform = rig
    manager = LocalPermissions()
    scope = Scope(Origin.DIRECT, ToolName.APPLICATION, Operation.OPEN, "Hidden")
    manager.grant(scope, 60)
    app = create(lambda *_: True, manager)
    app.event_bus.subscribe(EventType.TOOL_STARTED, lambda _: manager.revoke(scope))
    with pytest.raises(ToolPermissionDenied):
        app.agent.process("open application Hidden")
    data = app.tool_executor.journal.export()
    assert "Hidden" not in data
    assert json.loads(data)[-1]["reason"] == "stale"
    assert not platform.mock_calls


def test_approval_records_no_result_or_arguments(rig):
    create, platform = rig
    app = create(lambda *_: True)
    app.tool_executor.execute("process", action="check", process="Hidden")
    data = app.tool_executor.journal.export()
    assert "Hidden" not in data
    assert json.loads(data)[0]["action"] == "process.check"
    platform.is_process_running.assert_called_once_with("Hidden")


def test_late_write_failure_cancels_batch(rig, monkeypatch):
    create, platform = rig
    app = create(lambda *_: True)
    journal = app.tool_executor.journal
    monkeypatch.setattr(journal, "record", Mock(side_effect=[True, OSError("SECRET")]))
    with pytest.raises(ToolPermissionDenied):
        app.tool_executor.execute_ai_batch([
            ("open_application", {"application": "First"}),
            ("open_application", {"application": "Second"}),
        ])
    assert not platform.mock_calls


def test_confirmation_error_is_sanitized(rig):
    create, platform = rig
    app = create(Mock(side_effect=RuntimeError("SECRET")))
    with pytest.raises(ToolPermissionDenied) as error:
        app.agent.process("open application Demo")
    data = app.tool_executor.journal.export()
    assert "SECRET" not in str(error.value) + data
    assert json.loads(data)[0]["reason"] == "decision_error"
    assert not platform.mock_calls
