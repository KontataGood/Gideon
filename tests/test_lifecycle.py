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


def test_start_listener_cannot_reenter_lifecycle(app):
    def listener(_):
        with pytest.raises(RuntimeError):
            app.start()
        assert app.stop() is False
        assert app.running

    app.event_bus.subscribe(EventType.SYSTEM_STARTED, listener)
    app.start()
    assert app.stop()


@pytest.mark.parametrize("starting", [True, False])
def test_transition_has_one_owner(app, starting):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal
    from gideon.core.request_queue import RequestQueue

    entered, release = Signal(), Signal()
    closed = Mock()
    stopped = Mock()
    app.event_bus.subscribe(EventType.SYSTEM_STOPPED, stopped)

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return True

    if starting:
        app.event_bus.subscribe(EventType.SYSTEM_STARTED, pause)
    else:
        app.start()
        queue = Mock(spec=RequestQueue)
        queue.stop.side_effect = lambda **kw: pause() if queue.stop.call_count == 1 else True
        app.own_queue(queue)
        app.register_cleanup(closed)

    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(app.start if starting else app.stop)
        try:
            assert entered.wait(2)
            assert pool.submit(app.stop).result(timeout=1) is False
            with pytest.raises(RuntimeError):
                pool.submit(app.start).result(timeout=1)
            stopped.assert_not_called()
        finally:
            release.set()
        owner.result(timeout=2)
    if starting:
        assert app.stop()
    else:
        queue.stop.assert_called_once()
        closed.assert_called_once()
    stopped.assert_called_once()
    assert not app.running
    app.start()
    assert app.stop()


def test_resource_admission_closes_before_queue_wait(app):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal
    from gideon.core.request_queue import RequestQueue

    entered, release = Signal(), Signal()
    early, late = Mock(), Mock()
    queue = Mock(spec=RequestQueue)

    def drain(**kwargs):
        entered.set()
        assert release.wait(3)
        return True

    queue.stop.side_effect = drain
    app.start()
    app.own_queue(queue)
    app.register_cleanup(early)
    with ThreadPoolExecutor(max_workers=2) as pool:
        stopping = pool.submit(app.stop)
        try:
            assert entered.wait(2)
            with pytest.raises(RuntimeError):
                pool.submit(app.register_cleanup, late).result(timeout=1)
            with pytest.raises(RuntimeError):
                app.submit("late")
            assert not app.running
        finally:
            release.set()
        assert stopping.result(timeout=2)
    assert app.stop()
    early.assert_called_once()
    late.assert_not_called()


def test_queue_transfer_is_exclusive_and_terminal(app):
    from gideon.core.request_queue import RequestQueue

    other = assistant.Gideon(ai=Mock(), config=FakeConfig())
    queue = RequestQueue()
    app.start()
    other.start()
    app.own_queue(queue)
    try:
        with pytest.raises(RuntimeError):
            other.own_queue(queue)
    finally:
        assert app.stop()
        assert other.stop()
    app.start()
    try:
        with pytest.raises(RuntimeError):
            app.own_queue(queue)
    finally:
        assert app.stop()


def test_cleanup_does_not_hold_state_lock_or_accept_new_queue(app):
    from concurrent.futures import ThreadPoolExecutor
    from gideon.core.request_queue import RequestQueue

    candidate = RequestQueue()
    late = Mock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        def cleanup():
            with pytest.raises(RuntimeError):
                pool.submit(app.own_queue, candidate).result(timeout=1)
            with pytest.raises(RuntimeError):
                pool.submit(app.register_cleanup, late).result(timeout=1)

        app.start()
        app.register_cleanup(cleanup)
        assert app.stop()
    app.start()
    app.own_queue(candidate)
    assert app.stop()
    late.assert_not_called()
