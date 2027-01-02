"""Application lifecycle through the real factory, with offline SDK doubles."""
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gideon.ai import isolation, ollama_client
from gideon.core import assistant
from gideon.core.request_queue import RequestQueue
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def compose(monkeypatch):
    platform = Mock(spec=FakePlatform)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "offline")

    def create(sdk, **options):
        factory = Mock(return_value=sdk)
        module = SimpleNamespace(AsyncClient=factory) if options else SimpleNamespace(Client=factory)
        monkeypatch.setattr(ollama_client, "Client", None)
        monkeypatch.setitem(sys.modules, "ollama", module)
        host = assistant.Gideon(config=FakeConfig(), **options)
        host.start()
        return host

    yield create
    assert not platform.mock_calls


@pytest.mark.parametrize("owned_queue", [False, True])
def test_legacy_stays_incomplete_until_sdk_returns(compose, owned_queue):
    entered, release = Event(), Event()

    def send(**kwargs):
        entered.set()
        assert release.wait(5)
        return {"message": {"content": "late"}}

    sdk = Mock(chat=Mock(side_effect=send))
    host = compose(sdk)
    cleaned = Mock()
    host.register_cleanup(cleaned)
    with ThreadPoolExecutor(max_workers=1) as caller:
        try:
            if owned_queue:
                host.own_queue(RequestQueue(workers=1))
                pending = host.submit("hold")
            else:
                pending = caller.submit(host.agent.process_result, "hold")
            assert entered.wait(2)
            assert host.stop(timeout=0) is False
            assert not host.running
            assert host.agent.process_result("late")[1].reason == "cancelled"
            assert host.stop() is False
            cleaned.assert_not_called()
            sdk.close.assert_not_called()
            with pytest.raises(RuntimeError):
                host.start()
        finally:
            release.set()
            try:
                assert pending.result(timeout=2)[1].reason == "cancelled"
            finally:
                assert host.stop(timeout=2)
    assert host.agent.process_result("late")[1].reason == "cancelled"
    assert host.stop()
    host.start()
    try:
        assert host.agent.process("calculate 1+1") == "2"
    finally:
        assert host.stop()
    cleaned.assert_called_once()
    sdk.chat.assert_called_once()
    sdk.close.assert_called_once()


def test_async_stops_without_manual_release(compose):
    entered = Event()

    async def send(**kwargs):
        entered.set()
        await asyncio.wait_for(asyncio.Event().wait(), 5)

    sdk = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock())
    host = compose(sdk, queued=True)
    try:
        ticket = host.submit("hold")
        assert entered.wait(2)
        assert host.stop(timeout=2)
        assert ticket.result()[1].reason == "cancelled"
    finally:
        assert host.stop(timeout=2)
    sdk.chat.assert_awaited_once()
    sdk.close.assert_awaited_once()


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native supervisor")
def test_guarded_offline_double_is_reaped_before_release(compose, monkeypatch):
    entered = Event()
    children = []
    wait = isolation._wait

    def observe(child, seconds):
        if not children:
            children.append(child)
            entered.set()
        return wait(child, seconds)

    monkeypatch.setattr(isolation, "_wait", observe)

    def send(**kwargs):
        # Only this test double opts in. No message or tool data enters IPC.
        return {"message": {"content": isolation.queued_synthetic(mode="stall", guarded=True)}}

    sdk = Mock(chat=Mock(side_effect=send))
    host = compose(sdk)
    host.own_queue(RequestQueue(workers=1))
    states = []
    host.register_cleanup(lambda: states.append(children[0].poll()))
    try:
        ticket = host.submit("hold")
        assert entered.wait(2)
        assert host.stop(timeout=2)
        assert ticket.result()[1].reason == "cancelled"
        assert len(states) == 1 and states[0] is not None
        assert not isolation.cleanup_pending(ticket.request_id)
        sdk.chat.assert_called_once()
        sdk.close.assert_called_once()
    finally:
        try:
            assert host.stop(timeout=2)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)


@pytest.mark.parametrize("provider, queued, strict", [
    ("ollama", True, True), ("openai", True, True), ("unknown", True, True),
    ("synthetic", False, True), ("synthetic", True, False),
    ("synthetic", True, 1), ("synthetic", True, "false"),
])
def test_strict_factory_rejects_unproven_transport(monkeypatch, provider, queued, strict):
    sdk = Mock()
    monkeypatch.setitem(sys.modules, "ollama", sdk)
    with pytest.raises(ValueError):
        assistant.AIFactory.create_client(provider, "echo", queued=queued, strict_shutdown=strict)
    assert not sdk.mock_calls


def test_strict_host_rejects_spoofed_capability(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    path.write_text('{"ai":{"strict_shutdown":true,"provider":"synthetic","model":"echo"}}')
    config = assistant.ConfigManager(path)
    platform = Mock()
    monkeypatch.setattr(assistant.PlatformFactory, "create", platform)
    forged = Mock(guarded=True, strict_shutdown=True)
    with pytest.raises(ValueError):
        assistant.Gideon(ai=forged, config=config, queued=True)
    for value in (None, 1, "true"):
        config.set("ai.strict_shutdown", value)
        with pytest.raises(ValueError):
            assistant.Gideon(config=config, queued=True)
    platform.assert_not_called()
    assert not forged.mock_calls


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
def test_strict_host_shutdown(tmp_path, monkeypatch):
    from gideon.core.request_control import wait_for_cancellation

    path = tmp_path / "policy.json"
    path.write_text('{"ai":{"strict_shutdown":true,"provider":"synthetic","model":"echo"}}')
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "offline")
    entered = Event()

    def hold(*, mode, guarded):
        assert guarded is True and mode == "echo"
        entered.set()
        wait_for_cancellation(5)

    send = Mock(side_effect=hold)
    monkeypatch.setattr(isolation, "queued_synthetic", send)
    host = assistant.Gideon(config=assistant.ConfigManager(path), queued=True)
    host.start()
    try:
        assert host.agent.process_result("direct")[1].reason == "provider_failure"
        send.assert_not_called()
        ticket = host.submit("hold")
        assert entered.wait(2)
        assert host.stop(timeout=2)
        assert ticket.result()[1].reason == "cancelled"
        send.assert_called_once_with(mode="echo", guarded=True)
    finally:
        assert host.stop(timeout=2)


def test_strict_factory_rejects_other_modes_and_platforms(monkeypatch):
    create = assistant.AIFactory.create_client
    with pytest.raises(ValueError):
        create("synthetic", "stall", queued=True, strict_shutdown=True)
    monkeypatch.setattr(sys, "platform", "unsupported")
    with pytest.raises(ValueError):
        create("synthetic", "echo", queued=True, strict_shutdown=True)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("failure", [False, True])
def test_strict_guard_single_dispatch(monkeypatch, failure):
    send = Mock(return_value="verified")
    if failure:
        send.side_effect = isolation.ProviderError("unavailable")
    monkeypatch.setattr(isolation, "queued_synthetic", send)
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "offline")
    config = {"ai.strict_shutdown": True, "ai.provider": "synthetic", "ai.model": "echo"}
    host = assistant.Gideon(config=config, queued=True)
    host.start()
    try:
        ticket = host.submit("offline")
        reply, outcome = ticket.result(timeout=2)
        expected = (None, "provider_failure") if failure else ("verified", "ok")
        assert (reply, outcome.reason) == expected
        send.assert_called_once_with(mode="echo", guarded=True)
    finally:
        assert host.stop(timeout=2)


@pytest.mark.parametrize("source", [
    '{"ai.strict_shutdown":true}',
    '{"ai":{"strict_shutdown":false},"ai.strict_shutdown":true}',
])
def test_file_cannot_silently_ignore_literal_strict_key(tmp_path, source):
    path = tmp_path / "policy.json"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match="strict_shutdown"):
        assistant.ConfigManager(path)


# ADR local transfer proposal. Only the test host holds the approval channel.
_LOCAL = "http://127.0.0.1:1/api/chat"
_BODY = b'{"model":"fixture:v1","stream":false,"messages":[{"role":"user","content":"ping"}]}'


@pytest.fixture
def transfer_host():
    return _transfer_host(_LOCAL, _BODY)


def _transfer_host(expected_endpoint, expected_body, *, verify_peer=False):
    from threading import Lock
    from gideon.permissions import Permit

    lock = Lock()
    state = SimpleNamespace(now=0, accepted=Mock(), locked=lock.locked)
    active = approved_call = None
    session = object()
    peer = None
    observed = None
    generation = 0

    monitor = None

    def observe(instance, evidence, *, observer, lost_events):
        # Trusted synthetic observer only. Never use a caller-supplied service name as identity.
        nonlocal active, peer, observed, generation, monitor
        valid = (_preflight(evidence, mock_profile=True) and type(instance) is object
                 and type(observer) is object and type(lost_events) is int and lost_events == 0)
        with lock:
            generation += 1
            if (not valid or type(state.now) is not int or state.now < 0
                    or (observed is not None and state.now < observed)):
                active = peer = observed = monitor = None
                return
            if instance is not peer or observer is not monitor:
                active = None
            peer, observed, monitor = instance, state.now, observer

    if verify_peer:
        state.observe = observe

    def restart():
        nonlocal session, active, approved_call
        with lock:
            if session is None:
                raise RuntimeError("Retired host")
            session = active = approved_call = None
        return _transfer_host(expected_endpoint, expected_body, verify_peer=verify_peer)

    state.restart = restart

    def revoke():
        nonlocal active
        with lock:
            if active is None:
                return False
            active = None
            return True

    def approve(call, confirmed):
        nonlocal active, approved_call
        with lock:
            active = None
            if (session is None or confirmed is not True or type(call) is not object
                    or type(state.now) is not int or state.now < 0):
                return
            if verify_peer and (peer is None or observed != state.now):
                return
            baseline, issued = generation, state.now
            owner = session
            expires = issued + (2 if verify_peer else 5)

            def valid():
                nonlocal active
                if session is not owner or active is not permit:
                    return False
                if type(state.now) is not int or not issued <= state.now < expires:
                    active = None
                    return False
                return not verify_peer or (generation > baseline and observed == state.now)

            def consume():
                nonlocal active
                if not valid():
                    return False
                # Acceptance linearizes here under the same lock as revoke().
                active = None
                return True

            permit = Permit(valid, consume)
            active = permit
            approved_call = call

    def reserve(call):
        with lock:
            if call is not approved_call or active is None or not active.valid():
                return None
            original = active
        return lambda endpoint, body: attempt(call, endpoint, body, original)

    def bind(call):
        from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT

        if expected_endpoint != MOCK_ENDPOINT or expected_body != MOCK_BODY:
            return None
        with lock:
            if call is not approved_call or active is None:
                return None
            original = active

        def valid():
            with lock:
                return original.valid()

        return Permit(valid, lambda: attempt(call, expected_endpoint, expected_body, original))

    state.bind = bind
    state.reserve = reserve

    def attempt(call, endpoint, body, original=None):
        with lock:
            if (active is None or call is not approved_call
                    or (original is not None and active is not original)
                    or type(endpoint) is not str or endpoint != expected_endpoint
                    or type(body) is not bytes or body != expected_body
                    or not active.valid() or not active.consume()):
                return False
        state.accepted(endpoint, body)
        return True

    return state, approve, revoke, attempt


@pytest.mark.parametrize("case", [
    "missing", "denied", "truthy", "expired", "revoked", "reissued", "other_call",
    "external", "port", "query", "model", "content", "tools", "self_grant", "mutable",
])
def test_local_transfer_denies_before_post(transfer_host, case):
    state, approve, revoke, attempt = transfer_host
    call = object()
    if case != "missing":
        approve(call, {"denied": False, "truthy": 1}.get(case, True))
    if case == "expired":
        state.now = 5
    elif case == "revoked":
        revoke()
    elif case == "reissued":
        approve(object(), True)
    elif case == "other_call":
        call = object()
    endpoint = {
        "external": "https://example.invalid/api/chat",
        "port": _LOCAL.replace(":1/", ":2/"),
        "query": _LOCAL + "?extra",
    }.get(case, _LOCAL)
    body = {
        "model": _BODY.replace(b"v1", b"v2"),
        "content": _BODY.replace(b"ping", b"pong"),
        "tools": _BODY[:-1] + b',"tools":[]}',
        "self_grant": _BODY[:-1] + b',"approved":true}',
        "mutable": bytearray(_BODY),
    }.get(case, _BODY)
    assert attempt(call, endpoint, body) is False
    state.accepted.assert_not_called()


@pytest.mark.parametrize("lost", [False, True])
def test_local_transfer_consumes_before_dispatch(transfer_host, lost):
    state, approve, _, attempt = transfer_host
    call = object()
    approve(call, True)
    state.now = 4
    if lost:
        state.accepted.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            attempt(call, _LOCAL, _BODY)
    else:
        assert attempt(call, _LOCAL, _BODY)
    assert not attempt(call, _LOCAL, _BODY)
    state.accepted.assert_called_once_with(_LOCAL, _BODY)


# Offline acceptance specification. These opaque fixture pins never authorize a run.
def _pilot_profile():
    return dict(
        version="synthetic-build", service="fixture-instance",
        listener="127.0.0.1:11434", only_loopback=True, peer_verified=True,
        model="fixture:offline", digest="a" * 64, local_weights=True,
        no_cloud="1", startup_line="Ollama cloud disabled: true",
        same_start=True, egress_blocked=True, monitor_ready=True,
        prompt="ping", single_use=True, deadline_seconds=30,
    )


def _preflight(snapshot, *, mock_profile=False):
    expected = _mock_peer_profile() if mock_profile else _pilot_profile()
    return (type(snapshot) is dict and snapshot.keys() == expected.keys()
            and all(type(snapshot[k]) is type(v) and snapshot[k] == v
                    for k, v in expected.items()))


def test_ollama_pilot_preflight_requires_complete_snapshot():
    pilot_evidence = _pilot_profile()
    assert _preflight(pilot_evidence)
    for field in pilot_evidence:
        partial = pilot_evidence.copy()
        del partial[field]
        assert not _preflight(partial)


@pytest.mark.parametrize("change", [
    {"version": "other"}, {"service": "replacement"}, {"peer_verified": False},
    {"listener": "0.0.0.0:11434"}, {"only_loopback": False},
    {"model": "fixture:cloud"}, {"digest": "b" * 64}, {"local_weights": False},
    {"no_cloud": 1}, {"startup_line": "Ollama cloud disabled: false"},
    {"same_start": False}, {"egress_blocked": False}, {"monitor_ready": False},
    {"prompt": "other"}, {"single_use": 1}, {"deadline_seconds": 0}, {"tools": []},
])
def test_ollama_pilot_preflight_rejects_drift(change):
    assert not _preflight(_pilot_profile() | change)


def _pilot_verified(after, *, external_attempts, monitor_complete, posts, cleaned, confirmed):
    return (_preflight(after) and monitor_complete is True
            and type(external_attempts) is int and external_attempts == 0
            and type(posts) is int and posts == 1
            and cleaned is True and confirmed is True)


def test_ollama_pilot_preflight_alone_cannot_confirm_a_run():
    after = _pilot_profile()
    evidence = dict(external_attempts=0, monitor_complete=True, posts=1,
                    cleaned=True, confirmed=True)
    assert _pilot_verified(after, **evidence)
    assert not _pilot_verified(after | {"service": "replacement"}, **evidence)
    for change in ({"external_attempts": 1}, {"external_attempts": None},
                   {"monitor_complete": False}, {"posts": 2}, {"posts": 0},
                   {"cleaned": False}, {"confirmed": False}):
        assert not _pilot_verified(after, **(evidence | change))


@pytest.mark.parametrize("elapsed, reason", [
    (59.999, "ok"), (60, "provider_timeout"), (65.1386873, "provider_timeout"),
])
def test_pilot_default_async_deadline(compose, monkeypatch, elapsed, reason):
    from gideon.ai.async_transport import AsyncTransport
    from gideon.config.timeouts import DEFAULT_TIMEOUTS

    # Only this request's private loop sees the synthetic elapsed time.
    init = AsyncTransport.__init__
    clock = SimpleNamespace(now=100.0)

    def install_clock(transport, factory):
        init(transport, factory)
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock.now)

    async def send(**kwargs):
        clock.now += elapsed
        return {"message": {"content": "late"}, "load_duration": 57945100700}

    assert DEFAULT_TIMEOUTS.transport_seconds == 60
    assert DEFAULT_TIMEOUTS.request_seconds is None
    monkeypatch.setattr(AsyncTransport, "__init__", install_clock)
    sdk = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock())
    host = compose(sdk, queued=True)
    try:
        reply, outcome = host.submit("fixture", timeout=90).result(timeout=2)
    finally:
        assert host.stop(timeout=2)
    assert outcome.reason == reason
    assert reply == ("late" if reason == "ok" else None)
    sdk.chat.assert_awaited_once()
    sdk.close.assert_awaited_once()


@pytest.mark.parametrize("queued, ready, finish, limit, reason", [
    (0, None, 65.1386873, 90, "ok"),       # No observable phase boundary.
    (0, None, 80, 90, "ok"),              # No inferred 75-second cutoff.
    (0, None, 90, 120, "deadline"),
    (0, "cancel", 2, 90, "cancelled"),
    (0, 57.9451007, 65.1386873, 90, "ok"),
    (0, 75, 76, 90, "provider_timeout"),
    (0, 76, 77, 90, "provider_timeout"),
    (0, 10, 25, 90, "provider_timeout"),
    (0, 10, 26, 90, "provider_timeout"),
    (0, 74, 88.999, 90, "ok"),
    (30, 55, 61, 90, "deadline"),         # Both phases fit, total does not.
    (30, 15, 20, 50, "deadline"),         # A shorter caller deadline wins.
    (90, None, 1, 90, "deadline"),
])
def test_pilot_budget_contract(compose, monkeypatch, queued, ready, finish, limit, reason):
    from gideon.ai.transport import ProviderTimeout
    from gideon.core.request_control import checkpoint

    # Test-only provider with an optional ready event, no SDK or second send.
    clock = SimpleNamespace(now=100.0)
    host = compose(Mock())
    host.own_queue(RequestQueue(workers=1, clock=lambda: clock.now))
    process = host.agent.process_result
    send, close = Mock(), Mock()

    def dequeue(*args, **kwargs):
        clock.now += queued
        return process(*args, **kwargs)

    def probe(**kwargs):
        start = clock.now
        send()
        try:
            if ready == "cancel":
                host.agent.cancel_current()
                checkpoint()
            if ready is not None:
                clock.now = start + ready
                checkpoint()
                if clock.now >= start + 75:
                    raise ProviderTimeout()
                response_end = clock.now + 15
            clock.now = start + finish
            checkpoint()
            if ready is not None and clock.now >= response_end:
                raise ProviderTimeout()
            return "truncated"
        finally:
            close()

    monkeypatch.setattr(host.agent, "process_result", dequeue)
    monkeypatch.setattr(host.agent._ai, "chat", probe)
    try:
        reply, outcome = host.submit("fixture", timeout=min(90, limit)).result(timeout=2)
    finally:
        assert host.stop(timeout=2)
    assert outcome.reason == reason
    assert reply == ("truncated" if reason == "ok" else None)
    assert send.call_count == close.call_count == int(queued < limit)


def _approved_probe():
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT
    from gideon.ai.offline_admission import ProbeAdmission

    state, approve, revoke, _ = _transfer_host(MOCK_ENDPOINT, MOCK_BODY)
    call = object()
    approve(call, True)
    admission = ProbeAdmission(state.bind(call), MOCK_ENDPOINT, "fixture", "a" * 64, MOCK_BODY)
    return admission, state, revoke


@pytest.mark.parametrize("queued,elapsed,limit,reason", [
    (0, 65.1386873, 120, "ok"),
    (25, 64.999, 90, "ok"),
    (25, 65, 90, "deadline"),
    (25, 66, 90, "deadline"),
    (10, 35, 45, "deadline"),
    (90, 0, 90, "deadline"),
    (0, "before", 90, "cancelled"),
    (0, "during", 90, "cancelled"),
])
def test_pilot_absolute_deadline(compose, monkeypatch, queued, elapsed, limit, reason):
    from gideon.ai import async_transport

    clock = SimpleNamespace(now=38.009 if queued == 0 else 100.0)
    dequeued, release, entered = Event(), Event(), Event()
    budgets = []
    interrupted = Event()
    pending = []
    at_deadline = isinstance(elapsed, (int, float)) and queued + elapsed == min(90, limit) and elapsed > 0

    async def send(**kwargs):
        if elapsed == "during" or at_deadline:
            future = asyncio.get_running_loop().create_future()
            pending.append(future)
            if at_deadline:
                clock.now += elapsed  # wake the real asyncio timeout at the boundary
            entered.set()
            try:
                await future
            except asyncio.CancelledError:
                interrupted.set()
                raise
        clock.now += elapsed
        return "fixture reply"

    sdk = Mock(reply=AsyncMock(side_effect=send), close=AsyncMock())

    def make_queue(**options):
        return RequestQueue(clock=lambda: clock.now, **options)

    monkeypatch.setattr(assistant, "RequestQueue", make_queue)
    init = async_transport.AsyncTransport.__init__

    def install_clock(transport, factory):
        init(transport, factory)
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock.now)

    monkeypatch.setattr(async_transport.AsyncTransport, "__init__", install_clock)

    def client(probe, budget):
        budgets.append(budget)
        return sdk

    monkeypatch.setattr(async_transport.OfflineProbe, "__call__", client)
    host = compose(None, queued=True, ai=async_transport.OfflineProbe(90, _approved_probe()[0]))
    process = host.agent.process_result

    def dequeue(text, *, control):
        dequeued.set()
        assert release.wait(3)
        return process(text, control=control)

    monkeypatch.setattr(host.agent, "process_result", dequeue)
    try:
        ticket = host.submit("fixture", timeout=limit)
        assert dequeued.wait(2)
        clock.now += queued
        if elapsed == "before":
            assert host.cancel(ticket.request_id)
        release.set()
        if elapsed == "during":
            assert entered.wait(2)
            assert host.cancel(ticket.request_id)
        reply, outcome = ticket.result(timeout=2)
    finally:
        release.set()
        for future in pending:
            if not future.done():
                future.get_loop().call_soon_threadsafe(future.cancel)
        assert host.stop(timeout=2)

    started = elapsed != "before" and queued < min(90, limit)
    assert interrupted.is_set() == (elapsed == "during" or at_deadline)
    assert budgets == ([min(90, limit) - queued] if started else [])
    assert reply == ("fixture reply" if reason == "ok" else None)
    assert outcome.reason == reason
    assert sdk.reply.await_count == sdk.close.await_count == int(started)


@pytest.mark.parametrize("seconds", [True, None, "90", 90.0, 0, 61, 91])
def test_offline_probe_requires_explicit_integer(seconds):
    from gideon.ai.async_transport import OfflineProbe

    with pytest.raises(ValueError):
        OfflineProbe(seconds=seconds)


def test_probe_cannot_be_selected_by_model_or_request(compose):
    from gideon.ai.async_transport import OfflineProbe
    from gideon.ai.factory import AIFactory
    from gideon.config.timeouts import Timeouts

    with pytest.raises(ValueError):
        Timeouts(transport_seconds=90)
    with pytest.raises(ValueError):
        AIFactory.create_client("offline", "90", queued=True)
    host = compose(None, queued=True, ai=OfflineProbe(admission=_approved_probe()[0]))
    try:
        assert host.agent.request_timeout == 60
        ticket = host.submit('{"seconds":90,"model":"offline"}', timeout=120)
        assert ticket.result(timeout=2)[0] == "fixture reply"
        assert host.agent.request_timeout == 60
    finally:
        assert host.stop(timeout=2)


def test_offline_budget_cannot_be_claimed_by_another_factory(compose):
    from gideon.ai.async_transport import OfflineProbe

    observed = []

    class Lookalike(OfflineProbe):
        def __call__(self, budget):
            observed.append(budget)
            return super().__call__(budget)

    host = compose(None, queued=True, ai=Lookalike(90, _approved_probe()[0]))
    try:
        assert host.agent.request_timeout is None
        assert host.submit("fixture", timeout=120).result(timeout=2)[0] == "fixture reply"
        assert observed == [60]
    finally:
        assert host.stop(timeout=2)


def test_offline_budget_respects_shorter_transport_cap():
    from gideon.config.timeouts import Timeouts
    from gideon.core.request_control import RequestControl, offline_remaining, request_scope

    with request_scope(RequestControl(timeout=90), Timeouts(transport_seconds=20)):
        assert offline_remaining(90) == 20
    with request_scope(RequestControl()), pytest.raises(RuntimeError):
        offline_remaining(90)


@pytest.mark.parametrize("case", ["missing", "revoked", "expired", "restart", "once"])
def test_probe_admission(compose, monkeypatch, case):
    from gideon.ai import async_transport

    admission, state, revoke = _approved_probe()
    if case == "missing":
        admission = None
    elif case == "revoked":
        assert revoke()
    elif case == "expired":
        state.now = 5
    elif case == "restart":
        state.restart()

    dispatch = Mock(wraps=async_transport.run_queued_call)
    monkeypatch.setattr(async_transport, "run_queued_call", dispatch)
    host = compose(None, queued=True, ai=async_transport.OfflineProbe(admission=admission))
    try:
        reply, outcome = host.submit("fixture").result(timeout=2)
        retry, second = host.submit("fixture").result(timeout=2)
    finally:
        assert host.stop(timeout=2)
    assert retry is None and second.reason == "provider_failure"
    assert dispatch.call_count == state.accepted.call_count == int(case == "once")
    if case == "once":
        assert reply == "fixture reply" and outcome.reason == "ok"
    else:
        assert reply is None and outcome.reason == "provider_failure"


@pytest.mark.parametrize("start,limit", [(4.001, 60), (38.009, 90)])
@pytest.mark.parametrize("cap", [20, 60])
def test_offline_budget_rounding_at_admission(start, limit, cap):
    from gideon.config.timeouts import Timeouts
    from gideon.core.request_control import (
        RequestControl, RequestTimedOut, offline_remaining, request_scope,
    )

    now = start
    assert (start + limit) - start > limit  # Same tick, one ULP above the budget.
    control = RequestControl(timeout=limit, clock=lambda: now)
    with request_scope(control, Timeouts(transport_seconds=cap)):
        assert offline_remaining(limit) == (20 if cap == 20 else limit)
        now = start + limit - 1
        assert offline_remaining(limit) == 1
        now = start + limit
        with pytest.raises(RequestTimedOut):
            offline_remaining(limit)


def test_offline_budget_rejects_oversized_admission_even_after_wait():
    from math import nextafter
    from gideon.core.request_control import RequestControl, offline_remaining, request_scope

    now = 38.009
    control = RequestControl(timeout=nextafter(90, 91), clock=lambda: now)
    now += 1
    with request_scope(control), pytest.raises(RuntimeError, match="admission deadline"):
        offline_remaining(90)


@pytest.mark.parametrize("bad_tick", [37, float("nan"), float("inf")])
def test_offline_budget_rejects_invalid_clock(bad_tick):
    from gideon.core.request_control import (
        RequestControl, RequestTimedOut, offline_remaining, request_scope,
    )

    now = 38.009
    control = RequestControl(timeout=90, clock=lambda: now)
    with request_scope(control):
        now = bad_tick
        with pytest.raises(RequestTimedOut):
            offline_remaining(90)


def _mock_peer_profile():
    from gideon.ai._offline_ollama import MOCK_ENDPOINT

    return _pilot_profile() | {"listener": MOCK_ENDPOINT, "model": "fixture"}


@pytest.mark.parametrize("case", [
    "ok", "missing", "no_refresh", "replacement", "digest", "model", "cloud",
    "unknown", "expired", "rollback", "stale", "restored",
])
def test_probe_peer_at_dispatch(case):
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT
    from gideon.ai.offline_admission import ProbeAdmission

    state, approve, _, _ = _transfer_host(MOCK_ENDPOINT, MOCK_BODY, verify_peer=True)
    call, instance, observer = object(), object(), object()
    state.now = 10
    if case != "missing":
        state.observe(instance, _mock_peer_profile(), observer=observer, lost_events=0)
    approve(call, True)
    probe = ProbeAdmission(state.bind(call), MOCK_ENDPOINT, "fixture", "a" * 64, MOCK_BODY)
    state.now = {"expired": 12, "rollback": 9, "stale": 10}.get(case, 11)
    evidence = _mock_peer_profile()
    evidence.update({
        "digest": {"digest": "b" * 64}, "model": {"model": "other"},
        "cloud": {"no_cloud": "0"}, "unknown": {"egress_blocked": None},
    }.get(case, {}))
    if case != "no_refresh":
        state.observe(object() if case in ("replacement", "restored") else instance, evidence, observer=observer, lost_events=0)
    if case == "restored":
        state.observe(instance, _mock_peer_profile(), observer=observer, lost_events=0)
    if case == "stale":
        state.now = 11
    assert probe.consume() is (case == "ok")
    assert not probe.consume()
    assert state.accepted.call_count == int(case == "ok")


@pytest.mark.parametrize("call", [None, True, 1, "fixture"])
def test_transfer_requires_opaque_host_call_identity(transfer_host, call):
    state, approve, _, attempt = transfer_host
    approve(call, True)
    assert state.reserve(call) is None
    assert not attempt(call, _LOCAL, _BODY)
    state.accepted.assert_not_called()


@pytest.mark.parametrize("bad_tick", [False, 9, 15, float("-inf")])
def test_invalid_transfer_time_retires_reserved_call(transfer_host, bad_tick):
    state, approve, _, _ = transfer_host
    call = object()
    state.now = 10
    approve(call, True)
    attempt = state.reserve(call)
    state.now = bad_tick
    assert not attempt(_LOCAL, _BODY)
    state.now = 11
    assert not attempt(_LOCAL, _BODY)
    assert state.reserve(call) is None
    state.accepted.assert_not_called()


def test_expired_peer_window_cannot_revive_at_previous_observation():
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT

    state, approve, _, _ = _transfer_host(MOCK_ENDPOINT, MOCK_BODY, verify_peer=True)
    instance, call, observer = object(), object(), object()
    state.now = 10
    state.observe(instance, _mock_peer_profile(), observer=observer, lost_events=0)
    approve(call, True)
    state.now = 11
    state.observe(instance, _mock_peer_profile(), observer=observer, lost_events=0)
    attempt = state.reserve(call)
    state.now = 12
    assert not attempt(MOCK_ENDPOINT, MOCK_BODY)
    state.now = 11
    assert not attempt(MOCK_ENDPOINT, MOCK_BODY)
    state.accepted.assert_not_called()
