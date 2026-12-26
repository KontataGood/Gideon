import json
import logging
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from gideon.core import assistant
from gideon.core.request_queue import RequestQueue, Rejected
from gideon.core.event_type import EventType
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def build(monkeypatch):
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")

    def create(chat=None, confirm=None, timeout=None):
        platform = Mock(spec=FakePlatform)
        monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
        config = FakeConfig()
        if timeout is not None:
            config.get = lambda key, default=None: (
                {"request_seconds": timeout} if key == "timeouts" else default
            )
        ai = Mock()
        ai.chat.side_effect = chat
        app = assistant.Gideon(ai=ai, config=config, confirm_tool=confirm)
        return app, platform
    return create


@pytest.fixture
def queues():
    instances = []

    def create(**kwargs):
        instance = RequestQueue(**kwargs)
        instances.append(instance)
        return instance

    yield create
    for instance in instances:
        assert instance.stop(timeout=3)


def blocked(entered, release):
    def respond(**kwargs):
        entered.set()
        if not release.wait(3):
            raise AssertionError("test synchronization failed")
        return "done"
    return respond


def test_actual_overlap_and_private_histories(build, queues, caplog):
    caplog.set_level(logging.INFO, logger="gideon.diagnostics")
    gate = Barrier(2, timeout=3)

    def respond(messages, **kwargs):
        gate.wait()
        return messages[-1]["content"]

    one, _ = build(respond)
    two, _ = build(respond)
    queue = queues(workers=2, capacity=0)
    a = queue.submit(one.agent, "alpha")
    b = queue.submit(two.agent, "beta")
    assert a.request_id != b.request_id
    assert a.result(timeout=4)[0] == "alpha"
    assert b.result(timeout=4)[0] == "beta"
    assert "beta" not in repr(one.context.get_messages())
    assert "alpha" not in repr(two.context.get_messages())
    ids = {json.loads(r.message)["request_id"] for r in caplog.records
           if r.name == "gideon.diagnostics"}
    assert ids == {a.request_id, b.request_id}


def test_busy_overflow_cancel_pending_and_reuse(build, queues):
    entered, release = Event(), Event()
    queue = queues(workers=1, capacity=1)
    one, _ = build(blocked(entered, release))
    two, _ = build()
    three, _ = build()
    active = queue.submit(one.agent, "hold")
    try:
        assert entered.wait(2)
        with pytest.raises(Rejected, match="busy"):
            queue.submit(one.agent, "duplicate")
        waiting = queue.submit(two.agent, "never")
        with pytest.raises(Rejected, match="overflow"):
            queue.submit(three.agent, "calculate 2+3")
        with pytest.raises(TimeoutError):
            active.result(timeout=0)
        assert queue.cancel(waiting.request_id)
        assert waiting.result(timeout=0)[1].reason == "cancelled"
        assert not queue.cancel(waiting.request_id)
        two.ai.chat.assert_not_called()
        assert "never" not in repr(two.context.get_messages())
        next_job = queue.submit(three.agent, "calculate 2+3")
    finally:
        release.set()
    assert active.result(timeout=2)[0] == "done"
    assert next_job.result(timeout=2)[0] == "5"


@pytest.mark.parametrize("explicit", [True, False])
def test_deadline_includes_queue_wait(build, queues, explicit):
    clock = Mock(return_value=0)
    entered, release = Event(), Event()
    queue = queues(workers=1, capacity=1, clock=clock)
    first, _ = build(blocked(entered, release))
    second, platform = build(timeout=30 if explicit else 2, confirm=lambda *_: True)
    queue.submit(first.agent, "hold")
    try:
        assert entered.wait(2)
        job = queue.submit(second.agent, "open application Demo", timeout=2 if explicit else 30)
        clock.return_value = 2
    finally:
        release.set()
    assert job.result(timeout=2)[1].reason == "deadline"
    assert not platform.mock_calls
    assert "Demo" not in repr(second.context.get_messages())


def test_cancel_active_isolated_from_other_worker(build, queues):
    entered, release = Event(), Event()
    queue = queues(workers=2, capacity=0)
    one, _ = build(blocked(entered, release))
    two, _ = build()
    active = queue.submit(one.agent, "hold")
    try:
        assert entered.wait(2)
        assert queue.cancel(active.request_id)
        other = queue.submit(two.agent, "calculate 2+2")
        assert other.result(timeout=2)[0] == "4"
    finally:
        release.set()
    assert active.result(timeout=2)[1].reason == "cancelled"
    one.ai.chat.assert_called_once()


def test_stop_returns_incomplete_until_synchronous_call_returns(build, queues):
    entered, release = Event(), Event()
    queue = queues(workers=1, capacity=1)
    one, _ = build(blocked(entered, release))
    two, platform = build(confirm=lambda *_: True)
    active = queue.submit(one.agent, "hold")
    try:
        assert entered.wait(2)
        waiting = queue.submit(two.agent, "open application Demo")
        assert not queue.stop(timeout=0)
        assert waiting.result(timeout=0)[1].reason == "cancelled"
        with pytest.raises(Rejected, match="closed"):
            queue.submit(two.agent, "new")
    finally:
        release.set()
    assert queue.stop(timeout=2)
    assert queue.stop(timeout=0)
    assert active.result(timeout=0)[1].reason == "cancelled"
    assert not platform.mock_calls


def test_effect_arbitration_across_queues_and_cancel_before_effect(build, queues):
    entered, release = Event(), Event()
    first, platform = build(confirm=lambda *_: True)
    second, other = build(confirm=lambda *_: True)
    first.event_bus.subscribe(EventType.TOOL_STARTED, lambda e: (entered.set(), release.wait(3)))
    queue, separate = queues(workers=1), queues(workers=1)
    job = queue.submit(first.agent, "open application Demo")
    try:
        assert entered.wait(2)
        conflict = separate.submit(second.agent, "open application Other")
        assert conflict.result(timeout=2)[1].reason == "busy"
        assert queue.cancel(job.request_id)
    finally:
        release.set()
    assert job.result(timeout=2)[1].reason == "cancelled"
    assert not platform.mock_calls and not other.mock_calls
    assert separate.submit(second.agent, "open application Other").result(timeout=2)[1].status == "success"
    other.open_application.assert_called_once_with("Other")


@pytest.mark.parametrize("kwargs", [
    {"workers": True}, {"workers": 0}, {"workers": 9}, {"capacity": -1},
    {"capacity": 129}, {"capacity": False},
])
def test_invalid_bounds(kwargs):
    with pytest.raises(ValueError):
        RequestQueue(**kwargs)
