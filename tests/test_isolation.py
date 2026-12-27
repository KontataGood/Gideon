from time import monotonic
from unittest.mock import Mock

import pytest

from gideon.ai import isolation

UID = "ab" * 16


@pytest.mark.parametrize("mode, timeout, status", [
    ("echo", 3, "ok"), ("stall", 0.3, "deadline"),
])
def test_owned_child(monkeypatch, mode, timeout, status):
    original = isolation.subprocess.Popen
    children = []

    def launch(*args, **kwargs):
        assert set(kwargs["env"]) <= {"SystemRoot"}
        child = original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    start = monotonic()
    try:
        result = isolation.supervise_synthetic(UID, mode=mode, timeout=timeout)
        print(mode, result.shutdown, round(monotonic() - start, 4))
        assert result.request_id == UID and result.status == status
        assert len(children) == 1
        child = children[0]
        assert child.poll() is not None and child.stdin.closed and child.stdout.closed
        if mode == "echo":
            assert result.shutdown == "exited"
        else:
            assert result.shutdown in ("terminate", "kill")
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.mark.parametrize("uid, mode, timeout", [
    ("x", "echo", 1), (UID+"\n", "echo", 1), (UID, "shell", 1),
    (UID, "echo", True), (UID, "echo", float("nan")), (UID, "stall", 4),
])
def test_invalid_before_spawn(monkeypatch, uid, mode, timeout):
    launch = Mock()
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    with pytest.raises(ValueError):
        isolation.supervise_synthetic(uid, mode=mode, timeout=timeout)
    launch.assert_not_called()


def test_strict_response():
    valid = b"v1 ok " + UID.encode() + b"\n"
    for frame in (valid[:-1], valid * 2, b"x" * 65, valid.replace(b"ab", b"cd")):
        assert not isolation._valid_reply(frame, UID.encode())


def test_kill_escalation_on_double():
    child = Mock()
    child.poll.return_value = None
    expired = isolation.subprocess.TimeoutExpired("fake", 0)
    child.wait.side_effect = [expired, expired, 0]
    assert isolation._finish(child) == "kill"
    child.terminate.assert_called_once()
    child.kill.assert_called_once()
    assert [c.kwargs["timeout"] for c in child.wait.call_args_list] == [0.05, 0.2, 0.5]


def test_error_after_spawn_still_reaps_child(monkeypatch):
    wait = isolation._wait
    owned = []

    def fail_once(child, seconds):
        if not owned:
            owned.append(child)
            raise RuntimeError("synthetic failure")
        return wait(child, seconds)

    monkeypatch.setattr(isolation, "_wait", fail_once)
    try:
        with pytest.raises(RuntimeError, match="synthetic failure"):
            isolation.supervise_synthetic(UID, mode="stall", timeout=3)
        child, = owned
        assert child.poll() is not None and child.stdin.closed and child.stdout.closed
    finally:
        for child in owned:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.fixture
def tracked(monkeypatch):
    from threading import Event
    from gideon.core.request_queue import RequestQueue

    children, finished, ready = {}, [], [Event(), Event()]
    original, finish = isolation._wait, isolation._finish
    queues = []

    def observe(child, seconds):
        uid = isolation.current_request_id()
        if uid not in children:
            children[uid] = child
            ready[len(children) - 1].set()
        return original(child, seconds)

    def reap(child):
        finished.append(child)
        return finish(child)

    def make(**kwargs):
        queue = RequestQueue(**kwargs)
        queues.append(queue)
        return queue

    monkeypatch.setattr(isolation, "_wait", observe)
    monkeypatch.setattr(isolation, "_finish", reap)
    try:
        yield make, children, ready
    finally:
        try:
            for queue in queues:
                assert queue.stop(timeout=5)
            assert len(finished) == len(set(finished))
            for child in finished:
                assert child.poll() is not None and child.stdin.closed and child.stdout.closed
        finally:
            for child in set(finished).union(children.values()):
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)


def agent(mode="stall"):
    from gideon.ai.context import ContextManager
    from gideon.core.agent import Agent
    from gideon.core.request_router import RequestType

    ai, router = Mock(), Mock()
    ai.chat.side_effect = lambda **_: isolation.queued_synthetic(mode=mode)
    router.route.return_value.type = RequestType.AI
    return Agent(ai, Mock(), Mock(), ContextManager("synthetic"), router)


def test_cancel_one_then_shutdown_neighbor(tracked):
    make, children, ready = tracked
    queue = make(workers=2)
    first = queue.submit(agent(), "local")
    assert ready[0].wait(2)
    other = queue.submit(agent(), "local")
    assert ready[1].wait(2)
    assert queue.cancel(first.request_id)
    assert first.result(timeout=2)[1].reason == "cancelled"
    assert children[first.request_id].poll() is not None
    assert children[other.request_id].poll() is None
    assert queue.stop(timeout=2)
    assert other.result()[1].reason == "cancelled"
    assert children[other.request_id].poll() is not None


def test_waiting_cancel_and_expiry_never_spawn(tracked, monkeypatch):
    launch = Mock(wraps=isolation.subprocess.Popen)
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    make, children, ready = tracked
    clock = Mock(return_value=0)
    queue = make(workers=1, clock=clock)
    active = queue.submit(agent(), "hold")
    assert ready[0].wait(2)
    waiting = queue.submit(agent(), "cancel")
    expired = queue.submit(agent(), "expire", timeout=1)
    assert queue.cancel(waiting.request_id)
    clock.return_value = 1
    assert queue.cancel(active.request_id)
    assert waiting.result()[1].reason == "cancelled"
    assert expired.result(timeout=2)[1].reason == "deadline"
    assert list(children) == [active.request_id]
    launch.assert_called_once()


def test_cancel_while_spawning(tracked, monkeypatch):
    from threading import Event

    make, children, _ = tracked
    queue = make(workers=1)
    entered, release = Event(), Event()
    original = isolation.subprocess.Popen
    owned = []

    def launch(*args, **kwargs):
        child = original(*args, **kwargs)
        owned.append(child)
        entered.set()
        release.wait(3)
        return child

    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    ticket = queue.submit(agent(), "hold")
    try:
        assert entered.wait(2)
        assert queue.cancel(ticket.request_id)
    finally:
        release.set()
    assert ticket.result(timeout=2)[1].reason == "cancelled"
    assert len(owned) == 1 and owned[0].poll() is not None
    assert owned[0].returncode != 0


def test_queued_echo_and_active_deadline(tracked):
    make, children, ready = tracked
    queue = make(workers=1)
    assert queue.submit(agent("echo"), "local").result(timeout=4)[0] == "ok"
    ticket = queue.submit(agent(), "hold", timeout=0.5)
    assert ready[1].wait(2)
    assert ticket.result(timeout=2)[1].reason == "deadline"
    assert children[ticket.request_id].poll() is not None


def test_foreign_id_rejected_before_launch(monkeypatch):
    from gideon.core.request_control import RequestControl, request_scope

    launch = Mock()
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    with request_scope(RequestControl()):
        with pytest.raises(ValueError, match="mismatch"):
            isolation.supervise_synthetic(UID, mode="echo", timeout=1)
    with pytest.raises(RuntimeError, match="Active request"):
        isolation.queued_synthetic(mode="echo")
    launch.assert_not_called()
