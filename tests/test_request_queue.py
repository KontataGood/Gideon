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


def test_cancel_during_action_keeps_completed_count(build, queues):
    entered, release = Event(), Event()
    app, platform = build(confirm=lambda *_: True)
    platform.open_application.side_effect = lambda _: (entered.set(), release.wait(3))
    queue = queues(workers=1)
    job = queue.submit(app.agent, "open application Demo")
    try:
        assert entered.wait(2)
        assert queue.cancel(job.request_id)
    finally:
        release.set()
    reply, outcome = job.result(timeout=2)
    assert reply is None
    assert (outcome.status, outcome.reason, outcome.completed) == ("partial", "cancelled", 1)
    platform.open_application.assert_called_once_with("Demo")


def test_expired_waiter_releases_capacity_on_submission(build, queues):
    clock = Mock(return_value=0)
    entered, release = Event(), Event()
    app, _ = build(blocked(entered, release))
    waiter, _ = build()
    queue = queues(workers=1, capacity=1, clock=clock)
    queue.submit(app.agent, "hold")
    try:
        assert entered.wait(2)
        expired = queue.submit(waiter.agent, "expired", timeout=1)
        clock.return_value = 1
        current = queue.submit(waiter.agent, "calculate 2+2")
        assert expired.result()[1].reason == "deadline"
    finally:
        release.set()
    assert current.result(timeout=2)[0] == "4"
    waiter.ai.chat.assert_not_called()


def test_effect_failure_releases_slot_and_permissions_are_separate(build, queues):
    allowed, platform = build(confirm=lambda *_: True)
    denied, other = build()
    queue = queues(workers=1)
    platform.open_application.side_effect = RuntimeError("synthetic failure")
    first = queue.submit(allowed.agent, "open application Demo")
    assert first.result(timeout=2)[1].status == "uncertain"
    second = queue.submit(denied.agent, "open application Demo")
    assert second.result(timeout=2)[1].reason == "denied"
    assert not other.mock_calls
    platform.open_application.assert_called_once()


def test_stop_from_worker_and_no_self_join(build, queues):
    queue = queues(workers=1)
    seen = []

    def respond(**kwargs):
        seen.append(queue.stop(timeout=0))
        return "late"

    app, _ = build(respond)
    assert queue.submit(app.agent, "test").result(timeout=2)[1].reason == "cancelled"
    assert seen == [False]
    assert queue.stop(timeout=2)


@pytest.mark.parametrize("invalid", [-1, True, float("nan"), float("inf"), "3"])
def test_invalid_wait_timeout_rejected(queues, invalid):
    queue = queues(workers=1)
    with pytest.raises(ValueError):
        queue.stop(timeout=invalid)


def test_worker_interruption_closes_queue_and_resolves_waiters(build, queues):
    entered, release = Event(), Event()

    def interrupt(**kwargs):
        entered.set()
        release.wait(3)
        raise SystemExit("synthetic")

    first, _ = build(interrupt)
    second, _ = build()
    queue = queues(workers=1, capacity=1)
    running = queue.submit(first.agent, "test")
    try:
        assert entered.wait(2)
        pending = queue.submit(second.agent, "never")
    finally:
        release.set()
    assert running.result(timeout=2)[1].reason == "worker_interrupted"
    assert pending.result(timeout=2)[1].reason == "cancelled"
    second.ai.chat.assert_not_called()
    assert queue.stop(timeout=2)


def test_single_worker_fifo_and_no_duplicate_delivery(build, queues):
    entered, release = Event(), Event()
    first, _ = build(blocked(entered, release))
    calls = []

    def respond(messages, **kwargs):
        calls.append(messages[-1]["content"])
        return "ok"

    queue = queues(workers=1, capacity=4)
    queue.submit(first.agent, "hold")
    try:
        assert entered.wait(2)
        jobs = [queue.submit(build(respond)[0].agent, str(i)) for i in range(4)]
    finally:
        release.set()
    for job in jobs:
        assert job.result(timeout=2)[0] == "ok"
        assert job.result()[0] == "ok"
    assert calls == ["0", "1", "2", "3"]


def test_host_defers_cleanup_until_blocked_transport_returns(build, queues):
    entered, release = Event(), Event()
    host, platform = build(blocked(entered, release))
    waiting, other = build(confirm=lambda *_: True)
    queue = queues(workers=1, capacity=1)
    events = []
    host.event_bus.subscribe_all(lambda event: events.append(event.type))
    host.start()
    host.own_queue(queue)
    host.register_cleanup(lambda: events.append("released"))
    try:
        active = queue.submit(host.agent, "hold")
        assert entered.wait(2)
        pending = queue.submit(waiting.agent, "open application Demo")
        assert host.stop(timeout=0) is False
        assert not host.running
        assert events == [EventType.SYSTEM_STARTED]
        assert pending.result()[1].reason == "cancelled"
        with pytest.raises(Rejected, match="closed"):
            queue.submit(waiting.agent, "new")
        with pytest.raises(RuntimeError, match="Shutdown"):
            host.start()
        assert host.stop(timeout=0) is False
    finally:
        release.set()
    assert host.stop(timeout=2) is True
    assert active.result()[1].reason == "cancelled"
    host.stop()
    assert events == [EventType.SYSTEM_STARTED, EventType.SYSTEM_STOPPED, "released"]
    assert not platform.mock_calls and not other.mock_calls
    host.ai.chat.assert_called_once()


def test_queue_ownership_is_explicit_per_cycle(build, queues):
    host, _ = build()
    queue = queues(workers=1)
    with pytest.raises(RuntimeError):
        host.own_queue(queue)
    host.start()
    host.own_queue(queue)
    with pytest.raises(RuntimeError):
        host.own_queue(queues(workers=1))
    assert host.stop() is True
    host.start()
    host.own_queue(queues(workers=1))
    assert host.stop() is True


def test_host_stop_wakes_cooperative_transport_once(build, queues):
    from gideon.ai.transport import call_once
    from gideon.core.request_control import wait_for_cancellation

    entered = Event()
    events = []

    def send(budget):
        events.append("send")
        entered.set()
        wait_for_cancellation(min(5, budget))
        events.append("expired")
        return "late"

    host, platform = build(lambda **kwargs: call_once(send, ()))
    waiting, other = build(confirm=lambda *_: True)
    queue = queues(workers=1, capacity=1)
    host.event_bus.subscribe_all(lambda event: events.append(event.type))
    host.start()
    host.own_queue(queue)
    host.register_cleanup(lambda: events.append("released"))
    active = queue.submit(host.agent, "hold")
    assert entered.wait(2)
    pending = queue.submit(waiting.agent, "open application Demo")
    assert host.stop(timeout=2) is True
    assert active.result()[1].reason == pending.result()[1].reason == "cancelled"
    assert host.stop() is True
    assert events == [EventType.SYSTEM_STARTED, "send", EventType.SYSTEM_STOPPED, "released"]
    host.ai.chat.assert_called_once()
    waiting.ai.chat.assert_not_called()
    assert not platform.mock_calls and not other.mock_calls


def test_cooperative_wait_requires_scope_and_respects_cancellation():
    from gideon.core.request_control import (
        RequestCancelled, RequestControl, request_scope, wait_for_cancellation,
    )

    with pytest.raises(RuntimeError):
        wait_for_cancellation(0)
    control = RequestControl()
    with request_scope(control):
        wait_for_cancellation(0)
        for invalid in (True, -1, float("inf"), float("nan"), None):
            with pytest.raises(ValueError):
                wait_for_cancellation(invalid)
        control.cancel()
        with pytest.raises(RequestCancelled):
            wait_for_cancellation(1)


def test_cooperative_wait_stops_at_request_deadline():
    from gideon.core.request_control import (
        RequestControl, RequestTimedOut, request_scope, wait_for_cancellation,
    )

    clock = Mock(return_value=0)
    control = RequestControl(timeout=1, clock=clock)
    with request_scope(control):
        control._wait = Mock(side_effect=lambda _: setattr(clock, "return_value", 1))
        with pytest.raises(RequestTimedOut):
            wait_for_cancellation(5)
        control._wait.assert_called_once_with(1)


@pytest.mark.parametrize("mode", ["cooperative", "blocked", "read_timeout"])
def test_ollama_sdk_shutdown_boundary(mode, build, queues, monkeypatch):
    import httpx
    from gideon.ai import ollama_client
    from gideon.core.request_control import wait_for_cancellation

    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    import ollama

    entered, release = Event(), Event()
    events = []

    def respond(request):
        events.append(request.url.path)
        entered.set()
        if mode == "read_timeout":
            raise httpx.ReadTimeout("synthetic", request=request)
        if mode == "cooperative":
            wait_for_cancellation(5)
            events.append("expired")
        elif not release.wait(5):
            events.append("expired")
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "late"}})

    class Transport(httpx.MockTransport):
        def close(self):
            events.append("closed")
            super().close()

    monkeypatch.setattr(ollama_client, "Client", lambda **kwargs: ollama.Client(
        transport=Transport(respond), trust_env=False, **kwargs,
    ))
    client = ollama_client.OllamaClient("fake", host="http://mock.invalid")
    host, platform = build(client.chat)
    queue = queues(workers=1)
    host.start()
    host.own_queue(queue)
    host.register_cleanup(lambda: events.append("released"))
    ticket = queue.submit(host.agent, "hold")
    try:
        assert entered.wait(2)
        if mode == "blocked":
            assert host.stop(timeout=0.05) is False
            with pytest.raises(TimeoutError):
                ticket.result()
            assert events == ["/api/chat"]
        elif mode == "read_timeout":
            assert ticket.result(timeout=2)[1].reason == "provider_timeout"
        else:
            assert host.stop(timeout=2) is True
    finally:
        release.set()
        assert host.stop(timeout=2) is True
    if mode != "read_timeout":
        assert ticket.result()[1].reason == "cancelled"
    assert events == ["/api/chat", "closed", "released"]
    assert not platform.mock_calls


def test_async_cancel_by_ticket_preserves_neighbor_and_worker(build, queues):
    import asyncio
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call

    entered, neighbor = Event(), Event()
    release = Event()
    clients = [Mock(close=AsyncMock()) for _ in range(2)]
    calls = []

    async def send(client):
        calls.append(client)
        if client is clients[0]:
            entered.set()
            await asyncio.Event().wait()
        neighbor.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return "independent"

    def provider(client):
        return build(lambda **_: run_queued_call(lambda budget: client, send))[0]

    queue = queues(workers=2)
    first = queue.submit(provider(clients[0]).agent, "hold", timeout=5)
    second = queue.submit(provider(clients[1]).agent, "other", timeout=5)
    try:
        assert entered.wait(2) and neighbor.wait(2)
        assert not queue.cancel("missing")
        assert queue.cancel(first.request_id)
        assert first.result(timeout=2)[1].reason == "cancelled"
        assert not queue.cancel(first.request_id)
        clients[0].close.assert_awaited_once()
        clients[1].close.assert_not_awaited()
        with pytest.raises(TimeoutError):
            second.result()
    finally:
        release.set()
    assert second.result(timeout=2)[0] == "independent"
    assert queue.submit(build(lambda **_: "alive")[0].agent, "hello").result(timeout=2)[0] == "alive"
    assert queue.stop(timeout=2)
    for client in clients:
        assert calls.count(client) == 1
        client.close.assert_awaited_once()


def test_async_budget_after_queue_wait_and_stop(build, queues):
    import asyncio
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call

    clock = Mock(return_value=0)
    entered, release, sending = Event(), Event(), Event()
    first, _ = build(blocked(entered, release))
    client = Mock(close=AsyncMock())
    factory = Mock(return_value=client)

    async def send(_):
        sending.set()
        await asyncio.Event().wait()

    second, _ = build(lambda **_: run_queued_call(factory, send))
    queue = queues(workers=1, clock=clock)
    queue.submit(first.agent, "hold")
    try:
        assert entered.wait(2)
        ticket = queue.submit(second.agent, "queued", timeout=10)
        clock.return_value = 6
    finally:
        release.set()
    assert sending.wait(2)
    assert queue.stop(timeout=2)
    assert ticket.result()[1].reason == "cancelled"
    factory.assert_called_once_with(4)
    client.close.assert_awaited_once()


def test_async_repeated_cancel_waits_for_single_close(build, queues):
    import asyncio
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call

    sending, closing, release = Event(), Event(), Event()

    async def close():
        closing.set()
        while not release.is_set():
            await asyncio.sleep(0.01)

    async def send(_):
        sending.set()
        await asyncio.Event().wait()

    client = Mock(close=AsyncMock(side_effect=close))
    factory = Mock(return_value=client)
    host, _ = build(lambda **_: run_queued_call(factory, send))
    queue = queues(workers=1)
    ticket = queue.submit(host.agent, "hold", timeout=5)
    try:
        assert sending.wait(2)
        assert queue.cancel(ticket.request_id)
        assert closing.wait(2)
        assert queue.cancel(ticket.request_id)
        assert queue.stop(timeout=0) is False
        with pytest.raises(TimeoutError):
            ticket.result()
    finally:
        release.set()
    assert queue.stop(timeout=2)
    assert ticket.result()[1].reason == "cancelled"
    factory.assert_called_once()
    client.close.assert_awaited_once()


def test_async_inflight_deadline_does_not_retry(build, queues):
    import asyncio
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call

    async def send(_):
        await asyncio.Event().wait()

    client = Mock(close=AsyncMock())
    attempt = AsyncMock(side_effect=send)
    host, _ = build(lambda **_: run_queued_call(lambda budget: client, attempt))
    ticket = queues(workers=1).submit(host.agent, "hold", timeout=0.25)
    assert ticket.result(timeout=2)[1].reason == "deadline"
    attempt.assert_awaited_once_with(client)
    client.close.assert_awaited_once()


@pytest.mark.parametrize("mode, reason", [
    ("text", "ok"), ("batch", "ok"), ("denied", "denied"),
    ("cancel", "cancelled"), ("timeout", "provider_timeout"),
    ("cancel_followup", "cancelled"),
])
def test_queued_ollama_rounds(mode, reason, build, queues, monkeypatch, offline_ollama):
    import asyncio
    import httpx
    from gideon.ai.ollama_client import OllamaClient

    requests, closed = [], []
    entered = Event()
    batch = [
        {"function": {"name": "calculator", "arguments": {"expression": expr}}}
        for expr in ("2+2", "3*3")
    ]

    async def respond(request):
        requests.append(json.loads(request.content))
        if mode == "cancel" or (mode == "cancel_followup" and len(requests) == 2):
            entered.set()
            await asyncio.Event().wait()
        if mode == "timeout":
            raise httpx.ReadTimeout("synthetic")
        message = {"role": "assistant", "content": "done"}
        if mode in ("batch", "cancel_followup") and len(requests) == 1:
            message.update(content="", tool_calls=batch)
        if mode == "denied":
            message.update(content="", tool_calls=[{"function": {
                "name": "open_application", "arguments": {"application": "Fake"},
            }}])
        return httpx.Response(200, json={"message": message})

    class Local(httpx.MockTransport):
        async def aclose(self):
            closed.append(self)
            await super().aclose()

    offline_ollama(lambda: Local(respond))
    client = OllamaClient("synthetic", "http://mock.invalid", queued=True)
    host, platform = build(client.chat)
    executor = Mock(return_value=["4", "9"])
    if mode in ("batch", "cancel_followup"):
        monkeypatch.setattr(host.agent._tool_executor, "execute_ai_batch", executor)
    queue = queues(workers=1)
    ticket = queue.submit(host.agent, "hold", timeout=5)
    if mode in ("cancel", "cancel_followup"):
        assert entered.wait(2)
        assert queue.cancel(ticket.request_id)
    reply, outcome = ticket.result(timeout=3)
    assert outcome.reason == reason
    assert reply == ("done" if reason == "ok" else None)
    assert not platform.mock_calls
    rounds = 2 if mode in ("batch", "cancel_followup") else 1
    assert len(requests) == len(closed) == len(set(closed)) == rounds
    assert all(body["model"] == "synthetic" and body["think"] for body in requests)
    if rounds == 2:
        executor.assert_called_once_with([
            ("calculator", {"expression": "2+2"}), ("calculator", {"expression": "3*3"}),
        ])
        history = requests[1]["messages"]
        assert [m["content"] for m in history if m["role"] == "tool"] == ["4", "9"]


@pytest.mark.parametrize("mode, reason", [
    ("text", "ok"), ("batch", "ok"), ("denied", "denied"),
    ("cancel", "cancelled"), ("deadline", "deadline"),
    ("timeout", "provider_timeout"), ("duplicate", "request_error"),
])
def test_queued_openai_responses(mode, reason, build, queues, monkeypatch):
    import asyncio
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gideon.ai.openai_client import OpenAIClient

    class SDKTimeout(Exception):
        pass

    entered = Event()
    requests, clients = [], []

    async def create(**kwargs):
        requests.append(kwargs)
        entered.set()
        if mode in ("cancel", "deadline"):
            await asyncio.Event().wait()
        if mode == "timeout":
            raise SDKTimeout("synthetic")
        output = []
        if len(requests) == 1 and mode in ("batch", "duplicate"):
            output = [SimpleNamespace(
                type="function_call", name="calculator",
                call_id="a" if mode == "duplicate" else uid,
                arguments=json.dumps({"expression": expr}),
            ) for uid, expr in (("a", "2+2"), ("b", "3*3"))]
        if mode == "denied":
            output = [SimpleNamespace(type="function_call", name="open_application",
                                      call_id="a", arguments='{"application":"Fake"}')]
        return SimpleNamespace(output=output, output_text="done")

    def factory(*, api_key, max_retries, timeout):
        assert api_key == "synthetic" and max_retries == 0 and 0 < timeout <= 5
        client = SimpleNamespace(responses=SimpleNamespace(create=create), close=AsyncMock())
        clients.append(client)
        return client

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(
        AsyncOpenAI=factory, APITimeoutError=SDKTimeout,
    ))
    client = OpenAIClient("synthetic", "fake", queued=True)
    host, platform = build(client.chat)
    executor = Mock(return_value=["4", "9"])
    if mode in ("batch", "duplicate"):
        monkeypatch.setattr(host.agent._tool_executor, "execute_ai_batch", executor)
    queue = queues(workers=1)
    ticket = queue.submit(host.agent, "hold", timeout=0.3 if mode == "deadline" else 5)
    if mode == "cancel":
        assert entered.wait(2)
        assert queue.cancel(ticket.request_id)
    reply, result = ticket.result(timeout=3)
    assert result.reason == reason
    assert reply == ("done" if reason == "ok" else None)
    assert not platform.mock_calls
    assert len(requests) == len(clients) == (2 if mode == "batch" else 1)
    for sdk in clients:
        sdk.close.assert_awaited_once()
    assert any(t["name"] == "calculator" for t in requests[0]["tools"])
    if mode == "batch":
        executor.assert_called_once_with([
            ("calculator", {"expression": "2+2"}), ("calculator", {"expression": "3*3"}),
        ])
        items = requests[1]["input"][-4:]
        assert [item["type"] for item in items] == ["function_call"] * 2 + ["function_call_output"] * 2
        assert [item["call_id"] for item in items] == ["a", "b", "a", "b"]
        assert [item["output"] for item in items[2:]] == ["4", "9"]
    else:
        executor.assert_not_called()


def test_factory_queued_ollama_host_stop(build, queues, monkeypatch):
    import asyncio
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gideon.ai.factory import AIFactory

    entered = Event()

    async def send(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    sdk = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock())
    monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(AsyncClient=Mock(return_value=sdk)))
    client = AIFactory.create_client("ollama", "fake", queued=True)
    host, platform = build(client.chat)
    queue = queues(workers=1)
    host.start()
    host.own_queue(queue)
    ticket = queue.submit(host.agent, "hold", timeout=5)
    assert entered.wait(2)
    assert host.stop(timeout=2)
    assert ticket.result()[1].reason == "cancelled"
    assert host.stop()
    sdk.chat.assert_awaited_once()
    sdk.close.assert_awaited_once()
    assert not platform.mock_calls


def test_composed_ollama_cycle(monkeypatch):
    import asyncio
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    entered, closing, release = Event(), Event(), Event()
    platform = Mock(spec=FakePlatform)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")

    async def send(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def close():
        closing.set()
        while not release.is_set():
            await asyncio.sleep(0.01)

    sdk = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock(side_effect=close))
    second = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock(side_effect=close))
    factory = Mock(side_effect=[sdk, second])
    monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(AsyncClient=factory))
    host = assistant.Gideon(config=FakeConfig(), queued=True)
    with pytest.raises(RuntimeError):
        host.submit("early")
    host.start()
    try:
        ticket = host.submit("hold", timeout=5)
        assert entered.wait(2)
        assert host.stop(timeout=0) is False
        assert closing.wait(2)
        with pytest.raises(RuntimeError):
            host.submit("late")
        with pytest.raises(RuntimeError):
            host.start()
    finally:
        release.set()
        assert host.stop(timeout=2)
    assert ticket.result()[1].reason == "cancelled"
    sdk.close.assert_awaited_once()
    host.start()
    try:
        assert not host.cancel(ticket.request_id)
        entered.clear()
        again = host.submit("again", timeout=5)
        assert entered.wait(2)
        assert host.cancel(again.request_id)
        assert again.result(timeout=2)[1].reason == "cancelled"
    finally:
        assert host.stop(timeout=2)
    assert factory.call_count == 2
    for instance in (sdk, second):
        instance.chat.assert_awaited_once()
        instance.close.assert_awaited_once()
    assert not platform.mock_calls


def test_host_queue_is_explicit(build):
    host, _ = build()
    host.start()
    try:
        with pytest.raises(RuntimeError):
            host.submit("unexpected")
    finally:
        host.stop()
    with pytest.raises(ValueError, match="boolean"):
        assistant.Gideon(config=FakeConfig(), queued="false")


@pytest.mark.parametrize("slow", [False, True])
def test_queued_start_rollback(monkeypatch, slow):
    import asyncio
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    entered, release = Event(), Event()
    tickets, events = [], []
    failure = RuntimeError("startup failed")

    async def send(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def close():
        if slow:
            while not release.is_set():
                await asyncio.sleep(0.01)
        events.append("closed")

    first = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock(side_effect=close))
    second = Mock(chat=AsyncMock(return_value={"message": {"content": "ok"}}), close=AsyncMock())
    factory = Mock(side_effect=[first, second])
    monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(AsyncClient=factory))
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: Mock(spec=FakePlatform))
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "test")
    host = assistant.Gideon(config=FakeConfig(), queued=True)

    def submit(event):
        host.register_cleanup(lambda: events.append("released"))
        tickets.append(host.submit("hold", timeout=5))
        assert entered.wait(2)

    def fail(event):
        raise failure

    bus = host.event_bus
    bus.subscribe(EventType.SYSTEM_STARTED, submit)
    bus.subscribe(EventType.SYSTEM_STARTED, fail)
    bus.subscribe(EventType.SYSTEM_STOPPED, lambda _: events.append("stopped"))
    try:
        with pytest.raises(RuntimeError) as caught:
            host.start()
        assert caught.value is failure
        assert not host.running
        if slow:
            assert "stop" in failure.__notes__[0]
            assert not events
            with pytest.raises(RuntimeError, match="Shutdown"):
                host.start()
            release.set()
            assert host.stop(timeout=2)
        assert tickets[0].result()[1].reason == "cancelled"
        assert events == ["closed", "stopped", "released"]
        bus.unsubscribe(EventType.SYSTEM_STARTED, submit)
        bus.unsubscribe(EventType.SYSTEM_STARTED, fail)
        host.start()
        assert host.submit("again").result(timeout=2)[0] == "ok"
    finally:
        release.set()
        assert host.stop(timeout=2)
    for sdk in (first, second):
        sdk.chat.assert_awaited_once()
        sdk.close.assert_awaited_once()


def test_client_close_cannot_reenter_host_shutdown(monkeypatch):
    import asyncio
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    entered = Event()
    observations = []

    async def send(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def close():
        observations.append(host.stop())
        try:
            host.start()
        except RuntimeError:
            observations.append("rejected")

    client = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock(side_effect=close))
    monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(AsyncClient=Mock(return_value=client)))
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "test")
    host = assistant.Gideon(config=FakeConfig(), queued=True)
    host.start()
    try:
        ticket = host.submit("hold", timeout=5)
        assert entered.wait(2)
        assert host.stop(timeout=2)
    finally:
        assert host.stop(timeout=2)
    assert observations == [False, "rejected"]
    assert ticket.result()[1].reason == "cancelled"
    client.close.assert_awaited_once()


@pytest.mark.parametrize("phase", ["send", "close", "deadline"])
def test_shutdown_bounds(build, queues, phase):
    from time import monotonic
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call

    entered, release = Event(), Event()
    events = []

    def hold():
        entered.set()
        assert release.wait(3), "safety limit reached"

    async def send(_):
        events.append("send")
        if phase != "close":
            hold()  # deliberately block only the worker's loop
        return "discard"

    async def close():
        if phase == "close":
            hold()
        events.append("closed")

    client = Mock(close=AsyncMock(side_effect=close))
    host, platform = build(lambda **_: run_queued_call(lambda budget: client, send))
    host.start()
    host.own_queue(queues(workers=1))
    host.register_cleanup(lambda: events.append("released"))
    start = monotonic()
    ticket = host.submit("hold", timeout=0.25 if phase == "deadline" else 5)
    try:
        assert entered.wait(2)
        if phase == "deadline":
            with pytest.raises(TimeoutError):
                ticket.result(timeout=0.30)
        else:
            before = monotonic()
            assert host.stop(timeout=0.05) is False
            print(f"{phase} stop_ms={(monotonic()-before)*1000:.2f}")
            with pytest.raises(RuntimeError):
                host.start()
        with pytest.raises(TimeoutError):
            ticket.result()
        assert events == ["send"]
    finally:
        unblock = monotonic()
        release.set()
        reply, outcome = ticket.result(timeout=2)
        assert host.stop(timeout=2)
    end = monotonic()
    print(f"{phase} total_ms={(end-start)*1000:.2f} after_release_ms={(end-unblock)*1000:.2f}")
    assert reply is None
    assert outcome.reason == ("deadline" if phase == "deadline" else "cancelled")
    assert events == ["send", "closed", "released"]
    assert not platform.mock_calls


def test_shutdown_bounds_host_cleanup(build, queues):
    from time import monotonic

    host, _ = build()
    host.start()
    host.own_queue(queues(workers=1))
    completed = []

    def cleanup():
        Event().wait(0.10)  # bounded synthetic synchronous cleanup
        completed.append(True)

    host.register_cleanup(cleanup)
    before = monotonic()
    assert host.stop(timeout=0.01)
    elapsed = monotonic() - before
    print(f"cleanup stop_ms={elapsed*1000:.2f}")
    assert elapsed >= 0.09
    assert host.stop() and completed == [True]


def test_shutdown_bounds_cooperative(build, queues):
    import asyncio
    from time import monotonic
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call

    entered = Event()

    async def send(_):
        entered.set()
        await asyncio.wait_for(asyncio.Event().wait(), 3)

    client = Mock(close=AsyncMock())
    host, _ = build(lambda **_: run_queued_call(lambda budget: client, send))
    host.start()
    host.own_queue(queues(workers=1))
    ticket = host.submit("hold", timeout=5)
    assert entered.wait(2)
    before = monotonic()
    assert host.stop(timeout=1)
    print(f"cooperative stop_ms={(monotonic()-before)*1000:.2f}")
    assert ticket.result()[1].reason == "cancelled"
    client.close.assert_awaited_once()


@pytest.fixture
def offline_ollama(monkeypatch):
    # The SDK constructs default clients during import, before injection.
    for key in ("OLLAMA_API_KEY", "OLLAMA_HOST", "ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)
    import ollama

    def install(transport):
        monkeypatch.setattr(ollama, "Client", Mock(side_effect=AssertionError("sync fallback")))
        sdk = ollama.AsyncClient
        monkeypatch.setattr(ollama, "AsyncClient", lambda **kw: sdk(
            transport=transport(), trust_env=False, **kw,
        ))
        return sdk

    return install


def test_composed_ollama_sdk_shutdown(monkeypatch, offline_ollama):
    import asyncio
    import httpx

    entered, closing, release = Event(), Event(), Event()
    platform = Mock(spec=FakePlatform)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")
    attempts, closed, completed = [], [], []

    async def respond(request):
        attempts.append((request.method, request.url.path, json.loads(request.content)["model"]))
        entered.set()
        try:
            async with asyncio.timeout(5):
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Return a valid late reply even though the caller cancelled.
            completed.append("late")
            return httpx.Response(200, json={"message": {"role": "assistant", "content": "late"}})

    class Local(httpx.MockTransport):
        async def aclose(self):
            closing.set()
            if not await asyncio.to_thread(release.wait, 5):
                raise TimeoutError("test close gate")
            await super().aclose()
            completed.append("closed")

    sdk = offline_ollama(lambda: Local(respond))
    close = sdk.close

    async def counted_close(client):
        closed.append(client)
        await close(client)

    monkeypatch.setattr(sdk, "close", counted_close)
    host = assistant.Gideon(config=FakeConfig(), queued=True)
    host.start()
    try:
        ticket = host.submit("hold", timeout=10)
        assert entered.wait(2)
        assert host.stop(timeout=0) is False
        assert closing.wait(2)
        assert host.stop(timeout=0.05) is False
        with pytest.raises(TimeoutError):
            ticket.result()
    finally:
        release.set()
        assert host.stop(timeout=2)
    assert host.stop()
    reply, outcome = ticket.result()
    assert reply is None and outcome.reason == "cancelled"
    assert "late" not in repr(host.context.get_messages())
    assert attempts == [("POST", "/api/chat", "qwen3:4b")]
    assert len(closed) == 1 and completed == ["late", "closed"]
    assert not platform.mock_calls


def test_factory_task_cancellation_skips_send_and_closes_client(build, queues):
    import asyncio
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call

    client = Mock(close=AsyncMock())
    send = AsyncMock(return_value="late")

    def cancel_on_create(budget):
        asyncio.current_task().cancel()
        return client

    factory = Mock(side_effect=cancel_on_create)
    host = build(lambda **_: run_queued_call(factory, send))[0]
    queue = queues(workers=1)
    ticket = queue.submit(host.agent, "cancel at construction", timeout=5)
    response, outcome = ticket.result(timeout=3)
    assert response is None and outcome.reason == "cancelled"
    factory.assert_called_once()
    send.assert_not_called()
    client.close.assert_awaited_once()
    assert queue.submit(build(lambda **_: "ready")[0].agent, "next").result(timeout=3)[0] == "ready"


def test_partial_clock_rollback_cannot_restore_queue_budget(build, queues):
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call
    from gideon.core.request_control import checkpoint

    clock = Mock(return_value=0)
    client = Mock(close=AsyncMock())
    send = AsyncMock(return_value="late")

    def create(budget):
        clock.return_value = 4
        checkpoint()
        clock.return_value = 2  # still later than admission, earlier than last check
        return client

    host = build(lambda **_: run_queued_call(create, send))[0]
    queue = queues(workers=1, clock=clock)
    ticket = queue.submit(host.agent, "rollback", timeout=10)
    assert ticket.result(timeout=3)[1].reason == "deadline"
    send.assert_not_called()
    client.close.assert_awaited_once()


@pytest.mark.parametrize("fault", [2, 10, float("nan")])
def test_timed_out_control_stays_expired(fault):
    from gideon.core.request_control import RequestControl, RequestTimedOut

    clock = Mock(return_value=0)
    control = RequestControl(timeout=10, clock=clock)
    clock.return_value = 4
    assert control.remaining() == 6
    clock.return_value = fault
    with pytest.raises(RequestTimedOut):
        control.check()
    clock.return_value = 5
    with pytest.raises(RequestTimedOut):
        control.check()


def test_queue_cancel_during_final_clock_sample_prevents_send(build, queues):
    from unittest.mock import AsyncMock
    from gideon.ai.async_transport import run_queued_call
    from gideon.core.request_control import current_request_id

    armed = False
    cancellations = []

    def clock():
        nonlocal armed
        if armed:
            armed = False
            cancellations.append(queue.cancel(current_request_id()))
        return 0

    client = Mock(close=AsyncMock())
    send = AsyncMock(return_value="late")

    def create(budget):
        nonlocal armed
        armed = True
        return client

    queue = queues(workers=1, clock=clock)
    host = build(lambda **_: run_queued_call(create, send))[0]
    ticket = queue.submit(host.agent, "cancel at checkpoint", timeout=5)
    response, outcome = ticket.result(timeout=3)
    assert cancellations == [True]
    assert response is None and outcome.reason == "cancelled"
    send.assert_not_called()
    client.close.assert_awaited_once()


@pytest.mark.parametrize("during_sweep", [False, True])
def test_stop_inside_queue_clock_cannot_strand_ticket(build, queues, during_sweep):
    armed = False
    entered, release = Event(), Event()

    def clock():
        nonlocal armed
        if armed:
            armed = False
            queue.stop(timeout=0)
        return 0

    queue = queues(workers=1, capacity=2, clock=clock)
    send = Mock(return_value="unexpected")
    rejected = build(send)[0]
    try:
        if during_sweep:
            queue.submit(build(blocked(entered, release))[0].agent, "hold", timeout=10)
            assert entered.wait(2)
            waiting = queue.submit(build(send)[0].agent, "waiting", timeout=10)
        armed = True
        with pytest.raises(Rejected, match="closed"):
            queue.submit(rejected.agent, "late", timeout=10)
        if during_sweep:
            assert waiting.result()[1].reason == "cancelled"
    finally:
        release.set()
    assert queue.stop(timeout=3)
    send.assert_not_called()


@pytest.mark.parametrize("sweep", [False, True])
def test_clock_outside_queue_lock_allows_stop_and_cancel(build, queues, sweep):
    from concurrent.futures import ThreadPoolExecutor
    from threading import get_ident

    inside, resume, active, release = Event(), Event(), Event(), Event()
    submitter = None

    def clock():
        if get_ident() == submitter:
            inside.set()
            assert resume.wait(6)
        return 0

    queue = queues(workers=1, capacity=2, clock=clock)
    send = Mock(return_value="unexpected")
    late = build(send)[0]

    def submit():
        nonlocal submitter
        submitter = get_ident()
        return queue.submit(late.agent, "late", timeout=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            if sweep:
                queue.submit(build(blocked(active, release))[0].agent, "active", timeout=10)
                assert active.wait(2)
                pending = queue.submit(build(send)[0].agent, "pending", timeout=10)
            admission = pool.submit(submit)
            assert inside.wait(2)
            if sweep:
                assert pool.submit(queue.cancel, pending.request_id).result(timeout=2)
                assert pending.result()[1].reason == "cancelled"
            assert pool.submit(queue.stop, timeout=0).result(timeout=2) is False
        finally:
            resume.set()
            release.set()
        with pytest.raises(Rejected, match="closed"):
            admission.result(timeout=2)
    assert queue.stop(timeout=3)
    send.assert_not_called()
    if sweep:
        assert pending.result()[1].reason == "cancelled"


@pytest.mark.parametrize("fault", [False, RuntimeError("synthetic clock failure")])
def test_bad_queue_clock_cannot_revive_waiter(build, queues, fault):
    from threading import get_ident
    from gideon.core.request_control import RequestTimedOut

    submitter = get_ident()
    injected = []

    def clock():
        if get_ident() == submitter and injected:
            value = injected.pop()
            if isinstance(value, Exception):
                raise value
            return value
        return 0

    queue = queues(workers=1, capacity=1, clock=clock)
    never = Mock(return_value="unexpected")
    host = build(never)[0]
    injected.append(fault)
    with pytest.raises(RequestTimedOut):
        queue.submit(host.agent, "invalid admission", timeout=5)

    entered, release = Event(), Event()
    try:
        queue.submit(build(blocked(entered, release))[0].agent, "running", timeout=5)
        assert entered.wait(2)
        waiting = queue.submit(host.agent, "untrusted deadline", timeout=5)
        injected.append(fault)
        fresh = queue.submit(build(lambda **_: "fresh")[0].agent, "fresh", timeout=5)
        assert waiting.result()[1].reason == "deadline"
        assert not queue.cancel(waiting.request_id)
    finally:
        release.set()
    assert fresh.result(timeout=2)[0] == "fresh"
    assert waiting.result()[1].reason == "deadline"
    never.assert_not_called()
