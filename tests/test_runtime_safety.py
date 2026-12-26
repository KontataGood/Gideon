import json
import logging
from unittest.mock import Mock

import pytest

import main
from gideon.core import assistant
from gideon.core.event_type import EventType
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "SECRET")
    return assistant.Gideon(ai=Mock(), config=FakeConfig())


def test_cleanup_is_independent_and_once_per_shutdown(app):
    calls = []
    def fail(event):
        calls.append("failed")
        raise RuntimeError("FIRST")

    app.event_bus.subscribe(EventType.SYSTEM_STOPPED, fail)
    app.event_bus.subscribe(EventType.SYSTEM_STOPPED, lambda _: calls.append("next"))
    app.event_bus.subscribe_all(lambda e: calls.append(e.type.value))
    app.start()
    app.register_cleanup(lambda: calls.append("one"))
    app.register_cleanup(lambda: calls.append("two"))
    with pytest.raises(RuntimeError, match="FIRST"):
        app.stop()
    app.stop()
    assert calls == ["SYSTEM_STARTED", "failed", "next", "SYSTEM_STOPPED", "two", "one"]
    assert not app.running


def test_cleanup_failure_does_not_replace_startup_error(app):
    released = Mock()

    def start(event):
        app.register_cleanup(released)
        app.register_cleanup(Mock(side_effect=RuntimeError("cleanup")))
        raise ValueError("startup")

    app.event_bus.subscribe(EventType.SYSTEM_STARTED, start)
    with pytest.raises(ValueError, match="startup"):
        app.start()
    app.stop()
    released.assert_called_once_with()
    assert not app.running


def test_cancel_failure_cannot_skip_cleanup(app, monkeypatch):
    stopped, released = Mock(), Mock()
    app.event_bus.subscribe(EventType.SYSTEM_STOPPED, stopped)
    monkeypatch.setattr(app.agent, "cancel_current", Mock(side_effect=RuntimeError("cancel")))
    app.start()
    app.register_cleanup(released)
    with pytest.raises(RuntimeError, match="cancel"):
        app.stop()
    stopped.assert_called_once()
    released.assert_called_once()
    assert not app.running


def test_restart_during_stop_is_rejected(app):
    app.start()
    app.register_cleanup(app.start)
    with pytest.raises(RuntimeError):
        app.stop()
    assert not app.running
    app.start()
    app.stop()


def test_cleanup_requires_active_cycle(app):
    with pytest.raises(RuntimeError):
        app.register_cleanup(Mock())


def test_cli_safe_request_diagnostics(app, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(main, "Gideon", lambda: app)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    lines = iter(["SECRET", "open application SECRET", "calculate 4+3", "exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    app.ai.chat.side_effect = RuntimeError("SECRET")
    assert main.main() == 0
    assert "SECRET" not in caplog.text
    rows = [json.loads(r.message) for r in caplog.records if r.name == "gideon.diagnostics"]
    assert [row["reason"] for row in rows] == ["request_error", "denied", "ok"]
    assert len({row["request_id"] for row in rows}) == 3
    for row in rows:
        assert set(row) == {"event", "request_id", "status", "reason", "completed", "uncertain"}


@pytest.mark.parametrize("stage", ["dotenv", "init", "stop"])
def test_failure_has_no_traceback_or_raw_values(app, stage, monkeypatch, caplog):
    fail = Mock(side_effect=RuntimeError("SECRET"))
    monkeypatch.setattr(main, "load_dotenv", fail if stage == "dotenv" else lambda: None)
    monkeypatch.setattr(main, "Gideon", fail if stage == "init" else lambda: app)
    monkeypatch.setattr("builtins.input", lambda _: "quit")
    if stage == "stop":
        app.event_bus.subscribe(EventType.SYSTEM_STOPPED, fail)
    assert main.main() == 1
    assert "SECRET" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    assert any(r.name == "gideon.diagnostics" for r in caplog.records)


def test_diagnostic_failure_does_not_change_completed_result(app, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("SECRET")
    monkeypatch.setattr(logging.getLogger("gideon.diagnostics"), "log", broken)
    reply, outcome = app.agent.process_result("calculate 2+2")
    assert reply == "4" and outcome.status == "success"


def test_diagnostic_id_failure_does_not_discard_result(app, monkeypatch):
    from gideon.core import diagnostics
    monkeypatch.setattr(diagnostics, "uuid4", Mock(side_effect=OSError("SECRET")))
    reply, outcome = app.agent.process_result("calculate 2+2")
    assert reply == "4" and outcome.completed == 1


def test_untrusted_diagnostic_codes_are_not_serialized(caplog):
    from gideon.core.diagnostics import request_finished
    from gideon.core.outcome import Outcome
    caplog.set_level(logging.INFO)
    request_finished(Outcome("failed", "SECRET", 0, 0))
    request_finished(Outcome("success", "ok", "SECRET", 0))
    assert not caplog.records


def test_explicit_releases_run_even_when_another_release_fails(app):
    calls = []
    app.start()
    app.register_cleanup(lambda: calls.append("first"))
    app.register_cleanup(Mock(side_effect=RuntimeError("cleanup")))
    app.register_cleanup(lambda: calls.append("last"))
    with pytest.raises(RuntimeError, match="cleanup"):
        app.stop()
    app.stop()
    assert calls == ["last", "first"]
