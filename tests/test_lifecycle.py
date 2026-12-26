from unittest.mock import Mock

import pytest

import main
from gideon.core import assistant
from gideon.core.event import Event
from gideon.core.event_bus import EventBus
from gideon.core.event_type import EventType
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")
    return assistant.Gideon(ai=Mock(), config=FakeConfig())


def test_both_subscriber_lists_are_snapshotted():
    bus = EventBus()
    event = Event(EventType.SYSTEM_STARTED, {})
    calls = []

    def later(event):
        calls.append("later")

    def first(event):
        calls.append("first")
        bus.unsubscribe(event.type, first)
        bus.unsubscribe_all(later)
        bus.subscribe_all(lambda event: calls.append("new"))

    bus.subscribe(event.type, first)
    bus.subscribe(event.type, lambda event: calls.append("second"))
    bus.subscribe_all(later)
    bus.publish(event)
    bus.publish(event)
    assert calls == ["first", "second", "later", "second", "new"]


def test_remove_one_registration_at_a_time():
    bus = EventBus()
    event = Event(EventType.SYSTEM_STARTED, {})
    handler = Mock()
    bus.subscribe(event.type, handler)
    bus.subscribe(event.type, handler)
    bus.unsubscribe(event.type, handler)
    bus.publish(event)
    handler.assert_called_once_with(event)
    bus.unsubscribe(event.type, handler)
    bus.unsubscribe(event.type, handler)
    bus.unsubscribe_all(handler)


def test_failure_stops_delivery_and_rolls_back_start(app):
    failed = Mock(side_effect=RuntimeError("start"))
    reached = Mock()
    app.event_bus.subscribe(EventType.SYSTEM_STARTED, failed)
    app.event_bus.subscribe(EventType.SYSTEM_STARTED, reached)
    with pytest.raises(RuntimeError, match="start"):
        app.start()
    reached.assert_not_called()
    assert not app.running
    app.event_bus.unsubscribe(EventType.SYSTEM_STARTED, failed)
    app.start()
    app.start()
    reached.assert_called_once()
    app.stop()


def test_stop_error_leaves_state_stopped(app):
    failed = Mock(side_effect=RuntimeError("stop"))
    app.event_bus.subscribe(EventType.SYSTEM_STOPPED, failed)
    app.start()
    with pytest.raises(RuntimeError, match="stop"):
        app.stop()
    app.stop()
    assert not app.running
    failed.assert_called_once()


def test_cli_stop_failure_returns_nonzero(app, monkeypatch):
    app.event_bus.subscribe(EventType.SYSTEM_STOPPED, Mock(side_effect=RuntimeError("stop")))
    monkeypatch.setattr(main, "Gideon", lambda: app)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _: "quit")
    assert main.main() == 1
    assert not app.running


def test_failed_start_sends_cleanup_once(app):
    events = []
    app.event_bus.subscribe_all(lambda event: events.append(event.type))
    app.event_bus.subscribe_all(
        Mock(side_effect=[RuntimeError("startup"), None])
    )
    with pytest.raises(RuntimeError, match="startup"):
        app.start()
    app.stop()
    assert events == [EventType.SYSTEM_STARTED, EventType.SYSTEM_STOPPED]
    assert not app.running
