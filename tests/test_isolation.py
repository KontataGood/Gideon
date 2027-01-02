import sys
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
            if result.shutdown in ("grace", "exited"):
                assert child.returncode == 3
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
    identity = b"echo " + UID.encode() + b" " + b"1" * 16
    valid = b"v2 ok " + identity + b"\n"
    assert isolation._valid_reply(valid, identity)
    for frame in (valid[:-1], valid * 2, b"x" * 65, valid.replace(b"ab", b"cd"),
                  valid.replace(b"echo", b"stall"), valid.replace(b"v2", b"v1"),
                  valid.replace(b"1", b"0"), valid + b"\x00"):
        assert not isolation._valid_reply(frame, identity)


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


def _confirm_tracked_exit(uid, child):
    """After teardown, reconcile only a retained handle owned by this test."""
    with isolation._guard:
        entry = isolation._pending.get(uid)
        if entry is None or entry.child is not child:
            return
    assert isolation.confirm_exit(uid)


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
            for uid, child in children.items():
                _confirm_tracked_exit(uid, child)


def agent(mode="stall", *, guarded=False):
    from gideon.ai.context import ContextManager
    from gideon.core.agent import Agent
    from gideon.core.request_router import RequestType

    ai, router = Mock(), Mock()
    ai.chat.side_effect = lambda **_: isolation.queued_synthetic(mode=mode, guarded=guarded)
    router.route.return_value.type = RequestType.AI
    return Agent(ai, Mock(), Mock(), ContextManager("synthetic"), router)


@pytest.mark.parametrize("guarded", [False, True] if sys.platform in ("linux", "win32") else [False])
def test_cancel_one_then_shutdown_neighbor(tracked, guarded):
    make, children, ready = tracked
    queue = make(workers=2)
    first = queue.submit(agent(guarded=guarded), "local")
    assert ready[0].wait(2)
    other = queue.submit(agent(guarded=guarded), "local")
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


@pytest.mark.parametrize("failure", ["terminate", "kill", "unconfirmed"])
def test_quarantined_child_blocks_shutdown_and_replay(monkeypatch, failure):
    from unittest.mock import MagicMock
    from gideon.core.request_queue import RequestQueue, Rejected

    child = MagicMock()
    child.poll.return_value = None
    child.wait.side_effect = isolation.subprocess.TimeoutExpired("fake", 0)
    if failure != "unconfirmed":
        getattr(child, failure).side_effect = PermissionError("synthetic")
    launch = Mock(return_value=child)
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    # Simulate an IPC failure so escalation starts immediately.
    child.stdin.closed = False
    child.stdin.write.side_effect = BrokenPipeError()
    queue = RequestQueue(workers=1)
    try:
        ticket = queue.submit(agent(), "local")
        reply, outcome = ticket.result(timeout=2)
        assert reply is None and outcome.reason == "child_exit_unconfirmed"
        assert outcome.status != "success"
        with pytest.raises(Rejected):
            queue.submit(agent(), "again")
        with pytest.raises(isolation.ProviderError):
            isolation.supervise_synthetic(ticket.request_id, mode="echo", timeout=1)
        for _ in range(4):
            assert queue.stop(timeout=0.1) is False
        launch.assert_called_once()
        child.stdin.write.assert_called_once()
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        assert child.wait.call_count <= 5
        child.stdout.close.assert_called_once()
        child.stdin.close.assert_called_once()
    finally:
        child.poll.return_value = 0
        assert queue.stop(timeout=2)
    assert queue.stop()
    child.poll.reset_mock()
    assert queue.stop()
    child.poll.assert_not_called()


def test_late_confirmation_does_not_target_replacement(monkeypatch):
    from unittest.mock import MagicMock

    old, new = MagicMock(), MagicMock()
    old.poll.return_value = None
    old.stdin.write.side_effect = BrokenPipeError()
    old.wait.side_effect = isolation.subprocess.TimeoutExpired("fake", 0)
    new.poll.return_value = new.returncode = 0
    new.stdin.write.side_effect = len
    new.stdout.read.side_effect = lambda size: (
        b"" if size == 1 else b"v2 ok " + new.stdin.write.call_args.args[0][3:]
    )
    launch = Mock(side_effect=[old, new])
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    try:
        with pytest.raises(isolation.ChildExitUnconfirmed):
            isolation.supervise_synthetic(UID, mode="stall", timeout=1)
        old.poll.side_effect = PermissionError()
        assert not isolation.confirm_exit(UID)
        assert isolation.cleanup_pending(UID)
        with pytest.raises(isolation.ProviderError):
            isolation.supervise_synthetic("cd" * 16, mode="echo", timeout=1)
    finally:
        old.poll.side_effect = None
        old.poll.return_value = 0
        assert isolation.confirm_exit(UID)
    assert isolation.supervise_synthetic("cd" * 16, mode="echo", timeout=1).status == "ok"
    assert isolation.confirm_exit(UID)
    new.terminate.assert_not_called()
    new.kill.assert_not_called()
    assert launch.call_count == 2


@pytest.mark.parametrize("extra, code", [(b"", 3), (b"x", 2)])
def test_loss_of_only_writer(monkeypatch, extra, code):
    # Keep the process handle for cleanup, drop only the owner's IPC endpoint.
    children = []

    wait = isolation._wait

    def drop_writer(child, timeout):
        if children:
            return wait(child, timeout)
        children.append(child)
        assert not child.stdin.closed
        child.stdin.write(extra)
        child.stdin.close()
        assert child.wait(timeout=2) == code
        assert child.stdout.peek(1) == b""
        return True

    monkeypatch.setattr(isolation, "_wait", drop_writer)
    try:
        result = isolation.supervise_synthetic(UID, mode="stall", timeout=3)
        assert result.status == "invalid" and result.shutdown == "exited"
        assert len(children) == 1
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.mark.parametrize("failure", ["configure", "spawn", "membership", "body", None])
def test_job_ownership(failure):
    from gideon.ai._windows_job import _guard
    from contextlib import nullcontext

    api = Mock()
    job, child = object(), object()
    api.create.return_value = job
    api.member.return_value = failure != "membership"
    events = []

    def spawn(handle, owned):
        assert handle is job
        if failure == "spawn":
            raise OSError("incompatible outer job")
        owned.callback(events.append, "reaped")
        return child

    api.spawn.side_effect = spawn
    if failure == "configure":
        api.configure.side_effect = OSError("cannot set limits")
    expected = pytest.raises((OSError, RuntimeError)) if failure else nullcontext()
    with expected:
        with _guard(api) as (process, release):
            assert process is child
            api.member.assert_called_once_with(child, job)
            events.append("admitted")
            if failure == "body":
                raise RuntimeError("probe failure")
            release()
            release()
    api.close.assert_called_once_with(job)
    if failure == "configure":
        api.spawn.assert_not_called()
    assert events == ({"configure": [], "spawn": [], "membership": ["reaped"]}
                      .get(failure, ["admitted", "reaped"]))


def test_windows_job_native():
    import sys
    if sys.platform != "win32":
        pytest.skip("Win32 API required")
    from gideon.ai._windows_job import probe

    assert probe(drop_job=False) == 3  # graceful IPC exit
    # Writer remains open. No malformed frame, EOF, watchdog or fallback kill.
    assert probe(drop_job=True) not in (2, 3, 4, 98)


def test_guard_never_falls_back(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    monkeypatch.setattr(sys, "platform", "unsupported")
    for value in (None, 0, "false"):
        with pytest.raises(ValueError):
            isolation.supervise_synthetic(UID, mode="echo", timeout=1, guarded=value)
    with pytest.raises(isolation.ProviderError):
        isolation.supervise_synthetic(UID, mode="echo", timeout=1, guarded=True)
    launch.assert_not_called()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux supervisor")
@pytest.mark.parametrize("reply, writes", [(b"", []), (b"X", []), (b"AX", [b"G"])])
def test_guard_rejects_before_request(monkeypatch, reply, writes):
    import io
    import select

    child = Mock()
    child.stdout = io.BytesIO(reply)
    child.stdin.closed = False
    launch = Mock(return_value=child)
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    monkeypatch.setattr(select, "select", lambda reads, *_: (reads, [], []))
    with pytest.raises(isolation.ProviderError):
        isolation.supervise_synthetic(UID, mode="echo", timeout=1, guarded=True)
    assert [call.args[0] for call in child.stdin.write.call_args_list] == writes
    launch.assert_called_once()
    child.stdin.close.assert_called_once()
    assert child.stdout.closed


@pytest.mark.skipif(sys.platform != "linux", reason="Linux supervisor")
def test_guard_uses_original_deadline(monkeypatch):
    import select

    now = [0]
    child = Mock()
    child.stdin.closed = False

    def expire(reads, _, __, timeout):
        assert 0 < timeout <= 0.02
        now[0] = 2
        return reads, [], []

    monkeypatch.setattr(isolation, "monotonic", lambda: now[0])
    monkeypatch.setattr(isolation.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(select, "select", expire)
    result = isolation.supervise_synthetic(UID, mode="echo", timeout=1, guarded=True)
    assert result.status == "deadline"
    child.stdin.write.assert_not_called()


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native supervisor")
def test_guarded_echo(tracked):
    result = isolation.supervise_synthetic(UID, mode="echo", timeout=3, guarded=True)
    assert result == isolation.Result(UID, "ok", "exited")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux supervisor")
def test_guard_cancel_before_grant(monkeypatch):
    import select
    from gideon.core.request_control import RequestCancelled

    child = Mock()
    child.stdin.closed = False
    child.stdout.read.return_value = b"A"
    monkeypatch.setattr(isolation.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(select, "select", lambda reads, *_: (reads, [], []))

    def cancel_after_ready():
        if child.stdout.read.called:
            raise RequestCancelled()

    monkeypatch.setattr(isolation, "checkpoint", cancel_after_ready)
    with pytest.raises(RequestCancelled):
        isolation.supervise_synthetic(UID, mode="stall", timeout=3, guarded=True)
    child.stdin.write.assert_not_called()
    child.stdin.close.assert_called_once()
    child.stdout.close.assert_called_once()
    child.poll.assert_called_once()


@pytest.fixture
def job_double(monkeypatch):
    from gideon.ai import _windows_job

    api = Mock()
    api.create.return_value = "job"
    api.input.closed = False
    api.input.write.side_effect = len
    api.member.return_value = True
    api.win.WaitForSingleObject.return_value = 258
    api.win.GetExitCodeProcess.return_value = 98

    def spawn(job, rollback, *, supervisor):
        assert job == "job"
        supervisor._attach("process")

    api.spawn.side_effect = spawn
    monkeypatch.setattr(_windows_job, "_Windows", lambda: api)
    monkeypatch.setattr(sys, "platform", "win32")
    try:
        yield api
    finally:
        api.win.WaitForSingleObject.return_value = 0
        api.close.side_effect = None
        assert isolation.confirm_exit(UID)


@pytest.fixture
def exit_trace(monkeypatch):
    """One synthetic child per test. Keep only fixed stage and outcome codes."""
    from collections import deque

    events = deque(maxlen=16)
    finish, wait = isolation._finish, isolation._wait
    target, phase = None, "grace"

    def record(operation, result):
        events.append({"stage": phase, "operation": operation, "result": result})

    def observe_wait(child, seconds):
        if child is not target:
            return wait(child, seconds)
        try:
            exited = wait(child, seconds)
        except OSError:
            record("wait", "error")
            raise
        record("wait", "exit" if exited else "timeout")
        return exited

    def observe_finish(child):
        nonlocal target, phase
        target = child
        poll = child.poll

        def observe_poll():
            try:
                code = poll()
            except OSError:
                record("poll", "error")
                raise
            record("poll", "running" if code is None else "exit")
            return code

        def observe_signal(action, send):
            def signal():
                nonlocal phase
                phase = action
                try:
                    send()
                except OSError:
                    record("signal", "error")
                    raise
                record("signal", "sent")
            return signal

        monkeypatch.setattr(child, "poll", observe_poll)
        for action in ("terminate", "kill"):
            monkeypatch.setattr(child, action, observe_signal(action, getattr(child, action)))
        try:
            status = finish(child)
        except (isolation.ChildExitUnconfirmed, OSError):
            record("finish", "unconfirmed")
            phase = "late"
            raise
        record("finish", "exit")
        target = None
        monkeypatch.setattr(child, "poll", poll)
        return status

    monkeypatch.setattr(isolation, "_finish", observe_finish)
    monkeypatch.setattr(isolation, "_wait", observe_wait)
    return events


@pytest.mark.parametrize("exit_ms", [50, 51, 251, 751])
def test_job_exit_after_denied_termination(job_double, exit_ms, exit_trace):
    """Virtual time advances only through waits on the owned process handle."""
    from gideon.ai._windows_job import _JobChild

    api = job_double
    elapsed = 0

    def wait(handle, ms):
        nonlocal elapsed
        assert handle == "process"
        elapsed = min(exit_ms, elapsed + ms)
        return 0 if elapsed == exit_ms else 258

    api.win.WaitForSingleObject.side_effect = wait
    api.win.TerminateProcess.side_effect = PermissionError("synthetic")
    child = _JobChild()
    assert child.start()
    try:
        if exit_ms > 750:
            with pytest.raises(isolation.ChildExitUnconfirmed):
                isolation._cleanup(child, UID)
            assert isolation.cleanup_pending(UID)
            api.close.assert_not_called()
            assert elapsed == 750
            assert not isolation.confirm_exit(UID, budget=0)
            assert isolation.confirm_exit(UID, budget=0.05)
        else:
            assert isolation._cleanup(child, UID) == ("grace" if exit_ms == 50 else "exited")
        trace = [(e["stage"], e["operation"], e["result"]) for e in exit_trace]
        assert ("grace", "wait", "timeout" if exit_ms > 50 else "exit") in trace
        for stage, start, end in (("terminate", 50, 250), ("kill", 250, 750)):
            if exit_ms > start:
                assert (stage, "signal", "error") in trace
                assert (stage, "wait", "timeout" if exit_ms > end else "exit") in trace
        if exit_ms > 750:
            assert ("kill", "finish", "unconfirmed") in trace
            assert trace[-1] == ("late", "wait", "exit")
        assert "synthetic" not in repr(exit_trace)
        assert elapsed == exit_ms
        assert api.win.TerminateProcess.call_count == int(exit_ms > 50) + int(exit_ms > 250)
        assert [call.args[0] for call in api.close.call_args_list] == ["process", "job"]
        assert not isolation.cleanup_pending(UID)
        api.spawn.assert_called_once()
    finally:
        api.win.WaitForSingleObject.side_effect = None
        api.win.WaitForSingleObject.return_value = 0
        assert isolation.confirm_exit(UID)


def test_late_job_exit_needs_confirmation_after_poll(job_double, exit_trace):
    from gideon.ai._windows_job import _JobChild

    child = _JobChild()
    assert child.start()
    # Hold the process handle unsignalled through escalation and both checks.
    with pytest.raises(isolation.ChildExitUnconfirmed):
        isolation._cleanup(child, UID)
    for _ in range(2):
        assert isolation.confirm_exit(UID, budget=0.05) is False
    assert isolation.cleanup_pending(UID)
    job_double.win.WaitForSingleObject.return_value = 0
    assert child.poll() == 98  # previous teardown stopped here
    assert {"stage": "terminate", "operation": "signal", "result": "sent"} in exit_trace
    assert exit_trace[-1] == {"stage": "late", "operation": "poll", "result": "exit"}
    with pytest.raises(isolation.ProviderError, match="quarantined"):
        isolation.supervise_synthetic("cd" * 16, mode="echo", timeout=1, guarded=True)
    _confirm_tracked_exit(UID, object())
    assert isolation.cleanup_pending(UID)
    _confirm_tracked_exit(UID, child)
    assert not isolation.cleanup_pending(UID)
    job_double.spawn.assert_called_once()


@pytest.mark.parametrize("member", [True, False])
def test_job_quarantine_preserves_both_handles(job_double, member, monkeypatch):
    clock = iter([0, 0, 2])
    monkeypatch.setattr(isolation, "monotonic", lambda: next(clock))
    api = job_double
    api.member.return_value = member
    with pytest.raises(isolation.ChildExitUnconfirmed):
        isolation.supervise_synthetic(UID, mode="stall", guarded=True, timeout=1)
    assert api.input.write.call_count == int(member)
    assert not isolation.confirm_exit(UID)
    api.close.assert_not_called()
    with pytest.raises(isolation.ProviderError):
        isolation.supervise_synthetic(UID, mode="echo", guarded=True, timeout=1)
    api.spawn.assert_called_once()
    assert all(c.args[0] == "process" for c in api.win.TerminateProcess.call_args_list)
    api.win.WaitForSingleObject.return_value = 0
    assert isolation.confirm_exit(UID)
    assert isolation.confirm_exit(UID)
    assert [c.args for c in api.close.call_args_list] == [("process",), ("job",)]


def test_job_membership_error_after_transfer(job_double):
    api = job_double
    api.member.side_effect = OSError("verification error")
    api.win.WaitForSingleObject.return_value = 0
    api.close.side_effect = [None, OSError("job close"), None]
    with pytest.raises(isolation.ChildExitUnconfirmed):
        isolation.supervise_synthetic(UID, mode="echo", guarded=True, timeout=1)
    api.input.write.assert_not_called()
    assert isolation.cleanup_pending(UID)
    assert isolation.confirm_exit(UID)
    api.win.WaitForSingleObject.assert_called_once_with("process", 0)
    assert [c.args for c in api.close.call_args_list] == [("process",), ("job",), ("job",)]


def test_job_spawn_error_no_fallback(job_double):
    api = job_double
    api.spawn.side_effect = OSError("outer job")
    with pytest.raises(OSError, match="outer job"):
        isolation.supervise_synthetic(UID, mode="echo", guarded=True, timeout=1)
    api.input.write.assert_not_called()
    api.close.assert_called_once_with("job")
    api.win.TerminateProcess.assert_not_called()


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("role, phase", [
    ("observe", "armed"), ("observe", "running"),
    pytest.param("nested", "armed", marks=pytest.mark.skipif(
        sys.platform != "win32", reason="Windows Job limits")),
])
def test_owner_boundary(role, phase):
    import os
    from pathlib import Path
    import subprocess

    script = Path(__file__).with_name("_owner_crash.py").resolve()
    env = {"SystemRoot": os.environ["SystemRoot"]} if sys.platform == "win32" else {}
    subprocess.run([sys.executable, "-I", "-S", str(script), role, phase],
                   env=env, stdin=subprocess.DEVNULL, check=True, timeout=20)


def test_v2_request_is_closed_and_bounded():
    from gideon.ai._synthetic_worker import parse_request

    uid, invocation = UID.encode(), b"0" * 16
    valid = b"v2 echo " + uid + b" " + invocation + b"\n"
    assert parse_request(valid) == (b"echo", uid, invocation)
    for bad in (valid[:-1], valid + valid, valid.replace(b"v2", b"v1"),
                valid.replace(b"echo", b"path"), valid.replace(b"echo", b"exec"),
                valid.replace(uid, uid.upper()), valid.replace(invocation, b"x"),
                valid + b"SECRET", b"x" * 65):
        assert parse_request(bad) is None


@pytest.mark.parametrize("failure", ["stale", "trailing", "oversize", "lost", "short"])
def test_uncertain_ipc_never_resends_or_logs_frames(monkeypatch, caplog, failure):
    child = Mock(returncode=0)
    child.stdin.closed = False
    child.stdin.write.side_effect = len if failure != "short" else lambda frame: 1
    child.poll.return_value = 0

    def read(size):
        if failure == "lost":
            raise BrokenPipeError("SECRET")
        if failure == "oversize":
            return b"SECRET" + b"x" * 59
        if size == 1:
            return b"!"
        sent = child.stdin.write.call_args.args[0]
        identity = sent[3:]
        if failure == "stale":
            identity = identity[:-17] + b"1" * 16 + b"\n"
        return b"v2 ok " + identity

    child.stdout.read.side_effect = read
    launch = Mock(return_value=child)
    monkeypatch.setattr(isolation, "token_hex", lambda _: "0" * 16)
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    reply, outcome = agent("echo").process_result("SECRET")
    assert reply is None and outcome.status == "failed"
    assert outcome.reason == "provider_failure"
    launch.assert_called_once()
    child.stdin.write.assert_called_once()
    assert b"SECRET" not in child.stdin.write.call_args.args[0]
    assert "SECRET" not in caplog.text and "v2 ok" not in caplog.text
    assert all(call.args[0] <= 65 for call in child.stdout.read.call_args_list)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("sample", [0, 1])
def test_guarded_text_probe(sample, tracked):
    result = isolation.probe_text(UID, sample=sample, timeout=3)
    assert result == isolation.Result(UID, "ok", "exited")


@pytest.mark.parametrize("sample", [-1, 2, True, "SECRET", None])
def test_text_probe_never_accepts_free_text(monkeypatch, sample):
    launch = Mock()
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    with pytest.raises(ValueError, match="^Unknown synthetic sample.$"):
        isolation.probe_text(UID, sample=sample, timeout=1)
    with pytest.raises(ValueError):
        isolation.supervise_synthetic(UID, mode="text", timeout=1)
    launch.assert_not_called()


def test_text_length_checked_before_read():
    from gideon.ai import _synthetic_worker as wire

    stream = Mock()
    prefix = b"v3 text " + UID.encode() + b" " + b"0" * 16 + b" "
    for size in (b"0", b"-1", b"01", b"257", b"999", b"9" * 500):
        assert wire.read_text(prefix + size + b"\n", stream, b"text") is None
    for header in (prefix.replace(b"v3", b"v4"), prefix.replace(b"text", b"done"),
                   prefix.replace(b"ab", b"AB"), prefix + b"extra "):
        assert wire.read_text(header + b"1\n", stream, b"text") is None
    stream.read.assert_not_called()


def test_text_utf8_and_exact_eof():
    from io import BytesIO
    from gideon.ai import _synthetic_worker as wire

    uid, call = UID.encode(), b"0" * 16
    frame = wire.text_frame(b"text", uid, call, wire.SAMPLES[1])
    header, body = frame.split(b"\n", 1)
    assert len(body) == wire.TEXT_LIMIT == 256
    assert wire.read_text(header + b"\n", BytesIO(body), b"text") == (uid, call, "Я" * 128)
    for bad in (body[:-1], body + b"x", body * 2, b"X" * 256,
                body[:-2] + b"\xc0\xaf", body[:-3] + b"\xed\xa0\x80"):
        assert wire.read_text(header + b"\n", BytesIO(bad), b"text") is None
    with pytest.raises(ValueError, match="^Invalid synthetic frame.$"):
        wire.text_frame(b"text", uid, call, "SECRET\ud800")


@pytest.mark.parametrize("field", ["request", "call", "sample", "invalid"])
def test_text_response_mismatch_no_replay(monkeypatch, field, caplog):
    from io import BytesIO
    from gideon.ai import _synthetic_worker as wire

    child = Mock(returncode=0)
    child.stdin.write.side_effect = len
    child.stdin.closed = False
    child.poll.return_value = 0
    uid = b"c" * 32 if field == "request" else UID.encode()
    call = b"1" * 16 if field == "call" else b"0" * 16
    frame = wire.text_frame(b"done", uid, call, wire.SAMPLES[int(field == "sample")])
    child.stdout = BytesIO(frame if field != "invalid" else b"SECRET\xff\n")
    launch = Mock(return_value=child)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(isolation, "_admit_linux", lambda *_: True)
    monkeypatch.setattr(isolation, "token_hex", lambda _: "0" * 16)
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    result = isolation.probe_text(UID, sample=0, timeout=1)
    assert result.status == "invalid" and child.stdout.closed
    launch.assert_called_once()
    child.stdin.write.assert_called_once()
    assert "SECRET" not in repr(result) + caplog.text


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("offline_sdk", [False, True])
def test_queued_text_result(tracked, failure, offline_sdk, caplog, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "must-not-inherit")
    monkeypatch.setenv("HTTPS_PROXY", "must-not-inherit")
    make, _, _ = tracked
    instance = agent()
    results = []

    def adapter(**_):
        result = isolation.queued_text(simulate_error=failure, offline_sdk=offline_sdk)
        results.append(result)
        if result.status is not isolation.TextStatus.SUCCESS:
            raise isolation.ProviderError("Synthetic failure.")
        return "ok"

    instance._ai.chat.side_effect = adapter
    ticket = make(workers=1).submit(instance, "SECRET")
    reply, outcome = ticket.result(timeout=4)
    status = isolation.TextStatus.ERROR if failure else isolation.TextStatus.SUCCESS
    assert results == [isolation.TextResult(status, isolation.Execution.CONFIRMED)]
    assert reply == (None if failure else "ok")
    assert outcome.reason == ("provider_failure" if failure else "ok")
    assert not instance._tool_executor.mock_calls
    assert all(value not in caplog.text for value in ("SECRET", "fixture-error", "Hello", "Traceback"))


def test_text_result_refuses_invalid_state():
    with pytest.raises(ValueError):
        isolation.TextResult("ok", isolation.Execution.CONFIRMED)
    with pytest.raises(ValueError):
        isolation.TextResult(isolation.TextStatus.SUCCESS, isolation.Execution.UNKNOWN)
    with pytest.raises(ValueError):
        isolation.queued_text()


@pytest.mark.parametrize("case", [
    "status", "length", "utf8", "stale", "lost", "cancel", "deadline", "before",
])
def test_text_uncertain_delivery(monkeypatch, case, caplog):
    from io import BytesIO
    from gideon.core import request_control, request_queue

    control = request_control.RequestControl()
    child = Mock(returncode=0)
    child.poll.return_value = 0
    child.stdin.closed = False
    child.stdin.write.side_effect = len
    uid = control.request_id.encode()
    frame = isolation.failure_frame(uid, b"0" * 16)
    bad = {
        "status": frame.replace(b"fail", b"stop"),
        "length": frame + b"SECRET",
        "stale": frame.replace(uid, b"a" * 32),
        "utf8": b"v3 done " + uid + b" " + b"0" * 16 + b" 1\n\xff",
    }
    child.stdout = BytesIO(bad.get(case, frame))
    launch = Mock(return_value=child)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(isolation, "token_hex", lambda _: "0" * 16)
    monkeypatch.setattr(isolation, "_admit_linux", lambda *_: True)
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    monkeypatch.setattr(request_queue, "in_queue_request", lambda: True)
    if case == "lost":
        child.wait.side_effect = BrokenPipeError("SECRET")
    if case == "deadline":
        child.wait.side_effect = request_control.RequestTimedOut()
    if case == "cancel":
        child.wait.side_effect = request_control.RequestCancelled()
    with request_control.request_scope(control):
        if case == "before":
            control.cancel()
        result = isolation.queued_text(simulate_error=case != "utf8")
    expected = {"cancel": "cancelled", "before": "cancelled", "deadline": "deadline"}
    assert result.status.value == expected.get(case, "error")
    assert result.execution.value == ("not_sent" if case == "before" else "unknown")
    assert launch.call_count == child.stdin.write.call_count == int(case != "before")
    assert "SECRET" not in repr(result) + caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("event", ["socket.__new__", "socket.getaddrinfo", "socket.connect"])
def test_sdk_fixture_denies_network_events(event):
    from gideon.ai._offline_ollama import _audit

    with pytest.raises(PermissionError, match="^Offline fixture$"):
        _audit(event, ("SECRET",))


def test_sdk_switch_cannot_be_a_module_or_path(monkeypatch):
    from gideon.core import request_control, request_queue

    launch = Mock()
    monkeypatch.setattr(isolation.subprocess, "Popen", launch)
    monkeypatch.setattr(request_queue, "in_queue_request", lambda: True)
    with request_control.request_scope(request_control.RequestControl()):
        for value in ("ollama", "other.py", 1, None):
            with pytest.raises(ValueError):
                isolation.queued_text(offline_sdk=value)
    launch.assert_not_called()


def _watch_sdk_entry(monkeypatch):
    from threading import Event

    entered = Event()
    wait = isolation._wait

    def watch(child, seconds):
        if not entered.is_set() and not child.stdout.closed and isolation._sdk_marker_ready(child.stdout):
            assert child.stdout.read(1) == b"H"
            entered.set()
        return wait(child, seconds)

    monkeypatch.setattr(isolation, "_wait", watch)

    return entered


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("trigger", ["cancel", "deadline", "shutdown"])
def test_isolated_sdk_stop_after_post(tracked, monkeypatch, trigger):
    from threading import Event

    make, children, _ = tracked
    entered, expired = _watch_sdk_entry(monkeypatch), Event()
    queue = make(workers=1, clock=lambda: 10 if expired.is_set() else 0)
    instance = agent()
    results = []
    dispatch = Mock(wraps=isolation._supervise)
    monkeypatch.setattr(isolation, "_supervise", dispatch)

    def adapter(**_):
        result = isolation.queued_text(offline_sdk=True, hold_sdk=True)
        results.append(result)
        return "late response"  # Agent must discard this after cancellation or expiry.

    instance._ai.chat.side_effect = adapter
    ticket = queue.submit(instance, "fixture", timeout=8)
    assert entered.wait(3), "SDK never entered the mock POST"
    assert not queue.cancel(("1" if ticket.request_id[0] == "0" else "0") + ticket.request_id[1:])
    with pytest.raises(TimeoutError):
        ticket.result()

    if trigger == "cancel":
        assert queue.cancel(ticket.request_id)
    elif trigger == "deadline":
        expired.set()
    else:
        assert queue.stop(timeout=2)

    reply, outcome = ticket.result(timeout=2)
    child = children[ticket.request_id]
    assert child.poll() in ((98,) if sys.platform == "win32" else (-15, -9))
    assert child.stdin.closed and child.stdout.closed
    assert not isolation.cleanup_pending(ticket.request_id)
    assert queue.stop(timeout=2)
    reason = "deadline" if trigger == "deadline" else "cancelled"
    assert reply is None and outcome.reason == reason
    assert "late response" not in repr(instance._context.get_messages())
    assert results == [isolation.TextResult(isolation.TextStatus(reason), isolation.Execution.UNKNOWN)]
    dispatch.assert_called_once()
    instance._ai.chat.assert_called_once()
    assert not instance._tool_executor.mock_calls


@pytest.mark.parametrize("options", [
    {"hold_sdk": True},
    {"hold_sdk": True, "offline_sdk": True, "simulate_error": True},
    {"hold_sdk": "true", "offline_sdk": True},
])
def test_sdk_hold_requires_explicit_offline_mode(monkeypatch, options):
    from gideon.core import request_control, request_queue

    dispatch = Mock()
    monkeypatch.setattr(isolation, "_run", dispatch)
    monkeypatch.setattr(request_queue, "in_queue_request", lambda: True)
    with request_control.request_scope(request_control.RequestControl()):
        with pytest.raises(ValueError):
            isolation.queued_text(**options)
    dispatch.assert_not_called()


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("cancel", [False, True, "after_exit", "held_eof"])
def test_strict_host_native_echo(tracked, monkeypatch, cancel, exit_trace, capsys):
    import os
    from contextlib import ExitStack
    from threading import Event
    from gideon.core import assistant
    from tests.test_assistant import FakePlatform

    _, children, _ = tracked
    entered, release = Event(), Event()
    wait, finish = isolation._wait, isolation._finish
    completed, exits = [], []
    writers = ExitStack()
    if cancel == "held_eof":
        # Echo requires EOF. Keep only our own extra writer through escalation.
        if sys.platform == "win32":
            from gideon.ai._windows_job import _JobChild
            owner, method = _JobChild, "start"
        else:
            owner, method = isolation, "_admit_linux"
        admit = getattr(owner, method)

        def hold_writer(child, *args):
            admitted = admit(child, *args)
            if admitted:
                writers.callback(os.close, os.dup(child.stdin.fileno()))
            return admitted

        monkeypatch.setattr(owner, method, hold_writer)

    def after_dispatch(child, seconds):
        if child.stdin.closed and not entered.is_set():
            if cancel == "after_exit":
                # Hold the reply unread until the owned handle signals exit.
                assert wait(child, 2)
            entered.set()
            assert release.wait(5)
        return wait(child, seconds)

    def observe_exit(child):
        status = finish(child)
        completed.append((child, child.poll()))
        return status

    monkeypatch.setattr(isolation, "_wait", after_dispatch)
    monkeypatch.setattr(isolation, "_finish", observe_exit)
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "offline")
    config = {"ai.strict_shutdown": True, "ai.provider": "synthetic", "ai.model": "echo"}
    app = assistant.Gideon(config=config, queued=True)
    app.start()
    try:
        app.register_cleanup(lambda: exits.append(tuple(completed)))
        ticket = app.submit("offline", timeout=8)
        assert entered.wait(4)
        if cancel:
            assert app.cancel(ticket.request_id)
            assert app.stop(timeout=0) is False
            assert not exits
        release.set()
        reply, outcome = ticket.result(timeout=5)
        assert (reply, outcome.reason) == ((None, "cancelled") if cancel else ("ok", "ok")), exit_trace
        assert app.stop(timeout=3)
    finally:
        release.set()
        try:
            assert app.stop(timeout=5), exit_trace
        finally:
            writers.close()
            with capsys.disabled():
                stages = " ".join("/".join((e["stage"], e["operation"], e["result"]))
                                  for e in exit_trace)
                print(f"\nNative echo cancel={cancel} {stages}", flush=True)
    if cancel == "held_eof":
        assert {"stage": "grace", "operation": "wait", "result": "timeout"} in exit_trace
        assert {"stage": "terminate", "operation": "signal", "result": "sent"} in exit_trace
        assert any(e["stage"] in ("terminate", "kill") and e["operation"] == "wait"
                   and e["result"] == "exit" for e in exit_trace)
    assert exit_trace[-1]["operation"] == "finish" and exit_trace[-1]["result"] == "exit"
    child = children[ticket.request_id]
    assert child.poll() is not None
    assert completed == [(child, child.poll())]
    assert exits == [tuple(completed)]
    assert child.stdin.closed and child.stdout.closed
    assert not isolation.cleanup_pending(ticket.request_id)


def _offline_host(monkeypatch, *, hold, admit=None):
    from gideon.ai import ollama_client
    from gideon.core import assistant
    from tests.test_assistant import FakeConfig, FakePlatform

    results = []

    def chat(**_):
        if admit is not None and admit() is not True:
            raise isolation.ProviderError("Offline transfer denied.")
        result = isolation.queued_text(offline_sdk=True, hold_sdk=hold)
        results.append(result)
        if result.status is isolation.TextStatus.ERROR:
            raise isolation.ProviderError("Offline request failed.")
        return "verified" if result.status is isolation.TextStatus.SUCCESS else "late response"

    constructor = Mock()
    constructor.return_value.chat.side_effect = chat
    monkeypatch.setattr(ollama_client, "OllamaClient", constructor)
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Test")
    app = assistant.Gideon(config=FakeConfig(), queued=True)
    constructor.assert_called_once_with(model="qwen3:4b", queued=True)
    return app, constructor.return_value.chat, results


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("hold", [False, True])
def test_isolated_host_shutdown(tracked, monkeypatch, hold):
    _, children, _ = tracked
    if hold:
        entered = _watch_sdk_entry(monkeypatch)
    app, chat, results = _offline_host(monkeypatch, hold=hold)
    dispatch = Mock(wraps=isolation._supervise)
    monkeypatch.setattr(isolation, "_supervise", dispatch)
    exits = []
    app.start()
    try:
        ticket = app.submit("fixture", timeout=8)
        app.register_cleanup(lambda: exits.append(children[ticket.request_id].poll()))
        if hold:
            assert entered.wait(4)
        else:
            ticket.result(timeout=4)
        assert app.stop(timeout=2)
    finally:
        assert app.stop(timeout=3)
    reply, outcome = ticket.result()
    child = children[ticket.request_id]
    assert exits == [child.poll()] and exits[0] is not None
    assert child.stdin.closed and child.stdout.closed
    assert not isolation.cleanup_pending(ticket.request_id)
    assert (reply, outcome.reason) == ((None, "cancelled") if hold else ("verified", "ok"))
    assert "late response" not in repr(app.context.get_messages())
    status = isolation.TextStatus.CANCELLED if hold else isolation.TextStatus.SUCCESS
    execution = isolation.Execution.UNKNOWN if hold else isolation.Execution.CONFIRMED
    assert results == [isolation.TextResult(status, execution)]
    dispatch.assert_called_once()
    chat.assert_called_once()


def test_isolated_host_quarantine(job_double, monkeypatch):
    api = job_double
    api.input.write.side_effect = BrokenPipeError()
    app, chat, results = _offline_host(monkeypatch, hold=True)
    release = Mock()
    app.start()
    try:
        app.register_cleanup(release)
        ticket = app.submit("fixture", timeout=8)
        reply, outcome = ticket.result(timeout=3)
        assert reply is None and outcome.reason == "child_exit_unconfirmed"
        assert app.stop(timeout=1) is False
        assert isolation.cleanup_pending(ticket.request_id)
        release.assert_not_called()
        api.close.assert_not_called()
        with pytest.raises(RuntimeError):
            app.submit("late")
        with pytest.raises(RuntimeError):
            app.start()
    finally:
        api.win.WaitForSingleObject.return_value = 0
        assert app.stop(timeout=2)
    assert app.stop()
    assert not isolation.cleanup_pending(ticket.request_id)
    release.assert_called_once()
    chat.assert_called_once()
    api.spawn.assert_called_once()
    api.input.write.assert_called_once()
    assert api.close.call_count == 2
    assert not results


def _drop_receipt(monkeypatch):
    encode, decode = isolation.text_frame, isolation.read_text
    sent, dropped = [], []

    def capture(kind, uid, call, sample):
        frame = encode(kind, uid, call, sample)
        sent.append((kind, uid, call, sample))
        return frame

    def lose_body(header, stream, kind):
        # Observe the worker's receipt out of band. The supervisor sees EOF.
        dropped.append(decode(header, stream, kind))
        return decode(header, stream, kind)

    monkeypatch.setattr(isolation, "text_frame", capture)
    monkeypatch.setattr(isolation, "read_text", lose_body)
    return sent, dropped


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
def test_isolated_host_lost_reply(tracked, monkeypatch, caplog):
    _, children, _ = tracked
    sent, dropped = _drop_receipt(monkeypatch)
    app, chat, results = _offline_host(monkeypatch, hold=False)
    app.start()
    try:
        ticket = app.submit("PRIVATE_FIXTURE_ONLY", timeout=8)
        reply, outcome = ticket.result(timeout=5)
    finally:
        assert app.stop(timeout=3)

    chat.assert_called_once()
    (kind, uid, call, sample), = sent
    assert (kind, uid, sample) == (b"text", ticket.request_id.encode(), isolation.SAMPLES[0])
    assert dropped == [(uid, call, isolation.SAMPLES[1])]
    assert children[ticket.request_id].poll() == 0
    assert not isolation.cleanup_pending(ticket.request_id)
    assert results == [isolation.TextResult(isolation.TextStatus.ERROR, isolation.Execution.UNKNOWN)]
    assert reply is None and outcome.reason == "provider_failure"
    diagnostic = repr(results) + repr(outcome) + caplog.text
    for marker in ("PRIVATE_FIXTURE_ONLY", "Traceback", "Hello, мир", "Я" * 128):
        assert marker not in diagnostic


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("case", ["denied", "expired", "recipient", "model", "digest", "body", "ok", "lost"])
def test_guarded_transfer_permit(tracked, monkeypatch, case, caplog):
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT
    from gideon.ai.offline_admission import ProbeAdmission
    from tests.test_transport_shutdown import _transfer_host

    _, children, _ = tracked
    state, approve, _, _ = _transfer_host(MOCK_ENDPOINT, MOCK_BODY)
    call = object()
    approve(call, case != "denied")
    if case == "expired":
        state.now = 5
    endpoint = MOCK_ENDPOINT + "?extra" if case == "recipient" else MOCK_ENDPOINT
    body = MOCK_BODY.replace(b"ping", b"PRIVATE_FIXTURE_ONLY") if case == "body" else MOCK_BODY

    model = "other" if case == "model" else "fixture"
    digest = ("b" if case == "digest" else "a") * 64
    admission = ProbeAdmission(state.bind(call), endpoint, model, digest, body)

    permitted = case in ("ok", "lost")
    dispatch = Mock(wraps=isolation._supervise)
    monkeypatch.setattr(isolation, "_supervise", dispatch)
    if case == "lost":
        # The guarded worker only emits a receipt after checking exactly one POST.
        sent, dropped = _drop_receipt(monkeypatch)

    app, chat, results = _offline_host(monkeypatch, hold=False, admit=admission.consume)
    app.start()
    try:
        first = app.submit("PRIVATE_FIXTURE_ONLY", timeout=8)
        reply, outcome = first.result(timeout=5)
        retry, second = app.submit("PRIVATE_FIXTURE_ONLY", timeout=8).result(timeout=5)
    finally:
        assert app.stop(timeout=3)

    assert chat.call_count == 2
    assert retry is None and second.reason == "provider_failure"
    assert dispatch.call_count == state.accepted.call_count == len(children) == int(permitted)
    assert "PRIVATE_FIXTURE_ONLY" not in caplog.text + repr((results, outcome, second))
    assert '"content":"ping"' not in caplog.text
    if permitted:
        assert children[first.request_id].poll() == 0
        assert not isolation.cleanup_pending(first.request_id)
    if case == "ok":
        assert (reply, outcome.reason) == ("verified", "ok")
        assert results == [isolation.TextResult(isolation.TextStatus.SUCCESS, isolation.Execution.CONFIRMED)]
    else:
        assert reply is None and outcome.reason == "provider_failure"
        if case == "lost":
            (_, uid, call_id, _), = sent
            assert uid == first.request_id.encode()
            assert dropped == [(uid, call_id, isolation.SAMPLES[1])]
            assert results == [isolation.TextResult(isolation.TextStatus.ERROR, isolation.Execution.UNKNOWN)]
        else:
            assert not results


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("case", [
    "ok", "revoked", "expired", "reissued", "recipient", "model", "sample",
    "late_revoke", "late_revoke_lost",
])
def test_offline_post_checkpoint(tracked, monkeypatch, case):
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT
    from tests.test_transport_shutdown import _transfer_host

    # Compare the worker's single fixed profile against the host's own approval.
    endpoint = MOCK_ENDPOINT + "?extra" if case == "recipient" else MOCK_ENDPOINT
    body = {
        "model": MOCK_BODY.replace(b"fixture", b"other"),
        "sample": MOCK_BODY.replace(b"ping", b"pong"),
    }.get(case, MOCK_BODY)
    state, approve, revoke, _ = _transfer_host(endpoint, body)
    call = object()
    approve(call, True)
    consume = state.reserve(call)
    assert consume is not None

    late = case in ("late_revoke", "late_revoke_lost")
    if case == "late_revoke_lost":
        sent, dropped = _drop_receipt(monkeypatch)

    def after_acceptance(endpoint, body):
        # The supervisor cannot send Y until this callback returns.
        assert not state.locked()
        assert revoke() is False
        assert not consume(endpoint, body)

    if late:
        state.accepted.side_effect = after_acceptance

    def decide():
        # The worker has decoded IPC and checked the HTTPX request at this point.
        if case == "revoked":
            assert revoke() is True
        elif case == "expired":
            state.now = 5
        elif case == "reissued":
            revoke()
            approve(call, True)
        return consume(MOCK_ENDPOINT, MOCK_BODY)

    gate = Mock(side_effect=decide)
    attempt = isolation._Attempt(offline_sdk=True, before_post=gate)
    result = isolation._run(UID, "text", 3, True, isolation.SAMPLES[0], attempt)
    gate.assert_called_once_with()
    _, children, _ = tracked
    child, = children.values()
    # Exit 3 is reserved for Denied with an empty transport attempt list.
    accepted = case == "ok" or late
    assert child.poll() == (0 if accepted else 3)
    assert not isolation.cleanup_pending(UID)
    assert not consume(MOCK_ENDPOINT, MOCK_BODY)
    if not accepted:
        assert result.status == "invalid"
        state.accepted.assert_not_called()
        return

    state.accepted.assert_called_once_with(MOCK_ENDPOINT, MOCK_BODY)
    if case == "late_revoke_lost":
        (_, uid, call_id, _), = sent
        assert uid == UID.encode()
        assert dropped == [(uid, call_id, isolation.SAMPLES[1])]
        assert result.status == "invalid"
        assert attempt.execution is isolation.Execution.UNKNOWN
    else:
        assert result.status == "ok"
        assert attempt.execution is isolation.Execution.CONFIRMED


@pytest.mark.parametrize("lost", [False, True])
def test_transfer_host_restart(monkeypatch, lost):
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT
    from tests.test_transport_shutdown import _transfer_host

    unknown = isolation.TextResult(isolation.TextStatus.ERROR, isolation.Execution.UNKNOWN)
    confirmed = isolation.TextResult(isolation.TextStatus.SUCCESS, isolation.Execution.CONFIRMED)
    ipc = Mock(side_effect=[unknown, confirmed] if lost else [confirmed])
    monkeypatch.setattr(isolation, "queued_text", ipc)
    call = object()
    old, approve, _, old_attempt = _transfer_host(MOCK_ENDPOINT, MOCK_BODY)
    approve(call, True)
    stale = old.reserve(call)
    assert stale is not None

    def submit(app):
        reply, outcome = app.submit("fixture", timeout=3).result(timeout=2)
        return reply, outcome.reason

    denied = (None, "provider_failure")
    if lost:
        app, _, results = _offline_host(
            monkeypatch, hold=False, admit=lambda: stale(MOCK_ENDPOINT, MOCK_BODY))
        app.start()
        try:
            assert submit(app) == denied
        finally:
            assert app.stop(timeout=2)
        assert results == [unknown]
        ipc.assert_called_once()

    fresh, grant, _, attempt = old.restart()
    # Keep the same call identity and clock to isolate session retirement.
    assert not stale(MOCK_ENDPOINT, MOCK_BODY)
    assert old.reserve(call) is None
    approve(call, True)
    assert old.reserve(call) is None
    assert not old_attempt(call, MOCK_ENDPOINT, MOCK_BODY)
    assert fresh.reserve(call) is None
    current = stale
    app, _, results = _offline_host(
        monkeypatch, hold=False, admit=lambda: current(MOCK_ENDPOINT, MOCK_BODY))
    app.start()
    try:
        assert submit(app) == denied
        assert not attempt(call, MOCK_ENDPOINT, MOCK_BODY)
        grant(call, True)
        assert submit(app) == denied
        assert ipc.call_count == int(lost)
        fresh.accepted.assert_not_called()
        current = fresh.reserve(call)
        assert submit(app) == ("verified", "ok")
        assert submit(app) == denied
    finally:
        assert app.stop(timeout=2)
    assert results == [confirmed]
    assert ipc.call_count == int(lost) + 1
    fresh.accepted.assert_called_once_with(MOCK_ENDPOINT, MOCK_BODY)


@pytest.mark.parametrize("headers", [
    [("Host", "other.invalid:11434")],
    [("Host", "mock.invalid:11434"), ("Host", "other.invalid")],
    [("Proxy-Authorization", "fixture-only")],
])
def test_offline_recipient_headers_before_transport(headers):
    import httpx
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT, _check, _options

    respond = Mock(side_effect=AssertionError("Unexpected POST"))
    with httpx.Client(**_options({}, respond), event_hooks={"request": [_check]}) as client:
        with pytest.raises(RuntimeError, match="^Unexpected SDK request$"):
            client.post(MOCK_ENDPOINT, headers=headers, content=MOCK_BODY)
    respond.assert_not_called()


def test_offline_redirect_never_reposts():
    import httpx
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT, _check, _options

    respond = Mock(return_value=httpx.Response(
        307, headers={"Location": "http://other.invalid/api/chat"}))
    with httpx.Client(**_options({}, respond)) as client:
        assert not client.trust_env
        response = client.post(MOCK_ENDPOINT, content=MOCK_BODY)
    assert response.status_code == 307
    respond.assert_called_once()
    _check(respond.call_args.args[0])


@pytest.mark.parametrize("done, reason, content", [
    (True, "length", "offline"), (False, "stop", "offline"),
    (True, None, "offline"), (True, "stop", "offline "),
])
def test_offline_pilot_incomplete_reply(done, reason, content):
    from types import SimpleNamespace
    from gideon.ai._offline_ollama import _complete

    message = SimpleNamespace(role="assistant", content=content)
    assert not _complete(SimpleNamespace(done=done, done_reason=reason, message=message))


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("case", ["same", "replaced", "offline_unknown", "expired",
                                  "monitor_restart", "monitor_gap", "monitor_unknown"])
def test_offline_pilot_guarded_dispatch(tracked, case):
    from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT
    from gideon.ai.offline_admission import ProbeAdmission
    from tests.test_transport_shutdown import _mock_peer_profile, _transfer_host

    state, approve, _, _ = _transfer_host(MOCK_ENDPOINT, MOCK_BODY, verify_peer=True)
    peer, call, observer = object(), object(), object()
    state.now = 10
    state.observe(peer, _mock_peer_profile(), observer=observer, lost_events=0)
    approve(call, True)
    probe = ProbeAdmission(state.bind(call), MOCK_ENDPOINT, "fixture", "a" * 64, MOCK_BODY)

    def refresh():
        # Called only after the protected worker validates its fixed HTTP request.
        state.now = 12 if case == "expired" else 11
        evidence = _mock_peer_profile()
        if case == "offline_unknown":
            evidence["egress_blocked"] = None
        if case == "monitor_gap":
            state.observe(peer, evidence, observer=observer, lost_events=1)
        current = {"monitor_restart": object(), "monitor_unknown": None}.get(case, observer)
        state.observe(object() if case == "replaced" else peer, evidence, observer=current, lost_events=0)
        return probe.consume()

    gate = Mock(side_effect=refresh)
    attempt = isolation._Attempt(offline_sdk=True, before_post=gate)
    result = isolation._run(UID, "text", 3, True, isolation.SAMPLES[0], attempt)
    gate.assert_called_once_with()
    assert not probe.consume()
    child, = tracked[1].values()
    assert not isolation.cleanup_pending(UID)
    if case == "same":
        state.accepted.assert_called_once_with(MOCK_ENDPOINT, MOCK_BODY)
        assert child.poll() == 0 and result.status == "ok"
        assert attempt.execution is isolation.Execution.CONFIRMED
    else:
        state.accepted.assert_not_called()
        # Exit 3 requires a denial with zero HTTPX mock attempts.
        assert child.poll() == 3 and result.status == "invalid"
        assert attempt.execution is isolation.Execution.UNKNOWN


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
def test_accepted_connection_owner_before_payload():
    from tests._connection_probe import consistent, owned_pair, owner_check

    with owned_pair() as (conn, pair):
        with owner_check(conn) as check:
            assert consistent(conn, pair, check)
            assert not consistent(conn, pair[::-1], check)
            assert consistent(conn, pair, check)
    assert not consistent(conn, pair, lambda _: True)


@pytest.mark.parametrize("case", ["owner_changed", "unavailable", "peer_changed", "eof", "payload"])
def test_accepted_connection_rejects_drift(case):
    from tests._connection_probe import consistent

    pair = (("127.0.0.1", 33001), ("127.0.0.1", 33002))
    conn = Mock()
    conn.getsockname.return_value = pair[0]
    conn.getpeername.side_effect = [pair[1], ("127.0.0.1", 33003) if case == "peer_changed" else pair[1]]
    conn.recv.side_effect = [BlockingIOError(), {"eof": b"", "payload": b"x"}.get(case, BlockingIOError())]
    check = Mock(side_effect=[True, {"owner_changed": False, "unavailable": OSError()}.get(case, True)])
    assert not consistent(conn, pair, check)
    conn.send.assert_not_called()
    conn.sendall.assert_not_called()


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
@pytest.mark.parametrize("command,same_pair,calls", [
    (b"s", True, 1),   # original client socket
    (b"r", False, 0),  # reconnect to the same listener after the check
    (b"n", True, 0),   # final approval unavailable on the original socket
    (b"d", True, 0),   # duplicated socket with an identical endpoint tuple
])
def test_connection_selection_cannot_move(command, same_pair, calls):
    from tests._connection_probe import observe_dispatch

    assert observe_dispatch(command) == (True, same_pair, calls)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
@pytest.mark.parametrize("command,response,result", [
    (b"s", "ok", b"o"),
    (b"s", "redirect", b"r"),
    (b"s", "lost", b"u"),
    (b"n", "cancel", b"n"),
    (b"r", "reconnect", b"n"),
    (b"d", "duplicate", b"n"),
])
def test_sdk_get_on_selected_socket(command, response, result):
    from tests._connection_probe import observe_dispatch

    assert observe_dispatch(command, response=response) == result


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
@pytest.mark.parametrize("response,expected", [
    ("expired", b"e"),        # No GET, setup consumed the entire budget.
    ("split", b"o"),          # Partial body completes within budget.
    ("slow", b"t"),           # Unknown after two 30s advances, no renewal.
    ("cancel_wait", b"c"),    # Unknown after cancellation during body read.
    ("partial_loss", b"u"),   # Unknown after truncated body.
])
def test_selected_get_absolute_deadline(response, expected):
    from tests._connection_probe import observe_dispatch

    assert observe_dispatch(b"s", response=response) == expected


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
@pytest.mark.parametrize("mode", ["before", "blocked", "slow", "cancel"])
def test_pinned_get_watchdog(mode, capsys):
    from tests._connection_probe import observe_watchdog

    waited, cleanup, stage = observe_watchdog(mode)
    if mode != "cancel":
        assert waited >= 1.0
    with capsys.disabled():
        print(f"\nPinned watchdog {mode} wait={waited:.4f} cleanup={cleanup:.4f} {stage}",
              flush=True)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
@pytest.mark.parametrize("fault", [None, "operation", "request", "instance", "peer", "short"])
def test_worker_requires_bound_get_grant(fault):
    from tests._connection_probe import observe_bound_get

    assert observe_bound_get(fault) == (b"n" if fault else b"o")


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
@pytest.mark.parametrize("tick,revoke,after,expected", [
    (109, False, False, b"o"),  # Last admissible tick, one GET.
    (109, True, False, b"n"),   # Revoked at the same tick before commit.
    (110, False, False, b"n"),  # Exclusive expiry.
    (111, False, False, b"n"),
    (99, False, False, b"n"),   # Clock regressed before issue.
    (109, False, True, b"c"),   # One GET observed, cancelled with outcome UNKNOWN.
])
def test_bound_get_final_decision(tick, revoke, after, expected):
    from tests._connection_probe import observe_bound_get

    assert observe_bound_get(None, check_ns=tick, revoke=revoke, revoke_after=after) == expected


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned loopback fixture")
@pytest.mark.parametrize("cut,expected", [
    pytest.param(b"c", b"n", id="cancel-observed-before-write"),
    pytest.param(b"d", b"n", id="same-tuple-substitution-after-grant"),
    pytest.param(b"p", b"c", id="partial-write-unknown"),
    pytest.param(b"l", b"c", id="cancel-queued-after-last-check-unknown"),
])
def test_bound_get_after_final_grant(cut, expected):
    from tests._connection_probe import observe_bound_get

    assert observe_bound_get(None, cut=cut) == expected


@pytest.mark.parametrize("cut", range(5), ids=["offer", "reserve", "commit", "grant", "result"])
@pytest.mark.parametrize("fault", ["lost", "duplicate", "other_call"])
def test_grant_model_fault_at_each_handoff(cut, fault):
    from tests._grant_model import Peer, frame

    host, worker = Peer(host=True), Peer(host=False)
    route = (host, worker, host, worker, host)
    markers = (b"?", b"+", b"!", b">", b"=")
    wire = frame(b"?")
    for index, receiver in enumerate(route):
        if wire is None:
            break
        assert wire == frame(markers[index])
        if index == cut and fault == "lost":
            break
        if index == cut and fault == "other_call":
            wire = frame(markers[index], call=b"X" * 8)
        output = receiver.receive(wire, allowed=True, clean_exit=index == 4)
        if index == cut and fault == "duplicate":
            assert receiver.receive(wire) is None
        wire = output

    # No compensating retransmission. Even a late valid frame cannot revive a closed peer.
    host.close()
    worker.close()
    for receiver, marker in zip(route, markers):
        assert receiver.receive(frame(marker)) is None
    if fault == "duplicate":
        # A reply already in flight can still reach the opposite side.
        assert host.grants == int(cut >= 1)
        assert worker.writes == int(cut >= 2)
        expected = ("DENIED", "UNKNOWN", "UNKNOWN", "CONFIRMED", "CONFIRMED")[cut]
    else:
        assert host.grants == int(cut >= 3)
        assert worker.writes == int(cut >= 4)
        expected = "UNKNOWN" if cut >= 3 else "DENIED"
    assert host.outcome() == expected


def test_grant_model_requires_clean_exit_and_exact_approval():
    from tests._grant_model import Peer, frame
    from gideon.ai._synthetic_worker import FRAME_LIMIT

    assert len(frame(b"?")) == 55 <= FRAME_LIMIT
    for approval in (False, None, 1):
        host = Peer(host=True)
        assert host.receive(frame(b"?")) == frame(b"+")
        assert host.receive(frame(b"!"), allowed=approval) is None
        assert host.receive(frame(b"!")) is None and host.grants == 0
    host = Peer(host=True)
    host.receive(frame(b"?"))
    assert host.receive(frame(b"!"), allowed=True) == frame(b">")
    host.receive(frame(b"="), clean_exit=False)
    host.receive(frame(b"="), clean_exit=True)
    assert host.outcome() == "UNKNOWN"


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Owned IPC fixture")
@pytest.mark.parametrize("fault,status,outcome", [
    ("none", "complete", "CONFIRMED"),
    ("early", "truncated", "DENIED"),
    ("short", "truncated", "UNKNOWN"),
    ("extra", "trailing", "UNKNOWN"),
    ("stall", "deadline", "UNKNOWN"),
])
def test_grant_stream_exchange(fault, status, outcome):
    from tests._grant_stream import exchange

    assert exchange(fault) == (status, outcome)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("case,reason,state", [
    ("deny", "provider_failure", "DENIED"),
    ("deadline", "deadline", "DENIED"),
    ("lost", "provider_failure", "UNKNOWN"),
])
def test_queued_native_grant_recovery(tracked, monkeypatch, tmp_path, case, reason, state):
    from secrets import token_bytes

    from gideon.core import assistant
    from tests._grant_model import Peer
    from tests._native_grant import exchange

    make, children, _ = tracked
    clock = Mock(return_value=0)
    monkeypatch.setattr(assistant, "RequestQueue", lambda **kw: make(clock=clock, **kw))
    app, chat, _ = _offline_host(monkeypatch, hold=False)
    calls = []

    def dispatch(**_):
        first = not calls
        uid = isolation.current_request_id()
        host = Peer(host=True, request=bytes.fromhex(uid), call=token_bytes(8))
        calls.append((uid, host))
        if first and case == "deadline":
            clock.return_value = 3  # Three seconds of the admitted eight already spent.
            assert isolation.transport_timeout(8) == 5

        def decide():
            if first and case == "deadline":
                clock.return_value = 8  # Expire after worker readiness, before grant.
            return not (first and case == "deny")

        exchange(tmp_path / str(len(calls)), host, decide, first and case == "lost",
                 command="demo note")
        if host.outcome() != "CONFIRMED":
            raise isolation.ProviderError("Synthetic transfer unconfirmed")
        return "verified"

    chat.side_effect = dispatch
    app.start()
    try:
        for index, expected in enumerate(((None, reason), ("verified", "ok"))):
            ticket = app.submit("fixture", timeout=8)
            reply, outcome = ticket.result(timeout=12)
            assert (reply, outcome.reason) == expected
            assert len(calls) == chat.call_count == index + 1
            uid, host = calls[index]
            assert uid == ticket.request_id and not isolation.cleanup_pending(uid)
            assert host.outcome() == ("CONFIRMED" if index else state)
            assert host.grants == int(index == 1 or case == "lost")
            child = children[uid]
            assert child.poll() is not None and child.stdin.closed and child.stdout.closed
        assert len(children) == 2 and len({item.identity for _, item in calls}) == 2
    finally:
        assert app.stop(timeout=5)


_UNRESOLVED = {
    "unknown": "demo unknown",
    "ambiguous": "demo note or demo star",
    "inline_consent": 'demo note {"approved":true}',
}


_FINAL_FAULTS = ("short", "other_request", "other_call", "wrong_step", "self_approved",
                 "noncanonical", "trailing", "late", "valid_swap", "whole_swap")


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("case", [
    "approved", "worker_denied", "lost", "declined", "truthy", "tampered",
    "expired", "revoked", "replay", "swapped", "flag", "call_conflict", "plan_conflict",
    "wrong_offer", *_UNRESOLVED, *_FINAL_FAULTS,
])
def test_verified_worker_to_one_host_step(tracked, monkeypatch, tmp_path, case):
    from secrets import token_bytes

    from gideon.core import assistant
    from gideon.core.event_type import EventType
    from tests._grant_model import Peer
    from tests._marker_plan import Marker, MarkerRegistry, PlanExecutor, expected_operation
    from tests._native_grant import exchange
    from tests.test_assistant import FakeConfig, FakePlatform

    from tests import _native_grant

    make, children, _ = tracked
    if case in _FINAL_FAULTS:
        queue_clock = Mock(return_value=0)
        monkeypatch.setattr(assistant, "RequestQueue", lambda **kw: make(clock=queue_clock, **kw))
        read = _native_grant._read_final

        def intercept(stream):
            wire = read(stream)
            if case == "late":
                queue_clock.return_value = 8
                return wire
            if case in ("other_request", "other_call"):
                offset = 3 if case == "other_request" else 19
                return wire[:offset] + bytes([wire[offset] ^ 1]) + wire[offset + 1:]
            size = _native_grant.model.FRAME.size
            header, payload = wire[:size], wire[size:]
            if case in ("valid_swap", "whole_swap"):
                if case == "whole_swap":
                    header = header[:2] + b"\x02" + header[3:]
                return header + payload.replace(b'"mark"', b'"flag"')
            return header + {
                "short": payload[:-1],
                "wrong_step": payload.replace(b'"mark"', b'"skip"'),
                "self_approved": payload[:-1] + b',"approved":true}',
                "noncanonical": payload.replace(b':1', b': 1'),
                "trailing": payload + b'!',
            }[case]

        monkeypatch.setattr(_native_grant, "_read_final", intercept)
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "Fixture")
    monkeypatch.setattr(assistant, "ToolRegistry", MarkerRegistry)
    monkeypatch.setattr(assistant, "ToolExecutor", PlanExecutor)
    clock = Mock(return_value=10)
    approval = Mock(return_value={"declined": False, "truthy": 1, "inline_consent": False}.get(case, True))
    ai, marker = Mock(), Marker()
    app = assistant.Gideon(ai=ai, config=FakeConfig(), queued=True, confirm_tool=approval)
    app.tools.register(marker)
    assert app.tools.get_all() == [marker]
    executor = app.tool_executor
    hosts = []
    command = "demo star" if case in ("flag", "replay", "revoked", "expired") else "demo note"
    step = "flag" if command == "demo star" else "mark"
    operation = 2 if step == "flag" else 1
    if case == "wrong_offer":
        # A different valid command reaches the real worker. Its offer must fail before grant.
        monkeypatch.setattr(_native_grant, "_seed", lambda identity, _: identity + b"demo star")

    def chat(**kwargs):
        uid = isolation.current_request_id()
        if hosts:
            if case == "replay":
                return executor.plan.batch()
            assert marker.effects == [step]
            return "marked"
        message = kwargs["messages"][-1]
        assert message["role"] == "user"
        expected = expected_operation(message["content"])
        if expected is None:
            return "Choose one command: demo note or demo star."
        assert message["content"] == command
        host = Peer(host=True, request=bytes.fromhex(uid), call=token_bytes(8), operation=expected)
        if case == "wrong_offer":
            host.receive = Mock(wraps=host.receive)
        hosts.append(host)
        exchange(tmp_path / "worker", host, lambda: case != "worker_denied", case == "lost",
                 command=message["content"])
        assert children[uid].poll() == 0 and not isolation.cleanup_pending(uid)
        batch = executor.propose(host, clock)
        if case == "tampered":
            batch.calls[0].arguments["step"] = "flag"
        return batch

    def before_effect(event):
        if case == "swapped":
            from dataclasses import replace
            executor.plan = replace(executor.plan, step="flag", operation=2,
                                    canonical=_native_grant.model.PLANS[2])
        if case == "call_conflict":
            host, = hosts
            host.identity = host.identity[:-1] + bytes([host.identity[-1] ^ 1])
        if case == "plan_conflict":
            hosts[0].confirmed_plan = _native_grant.model.PLANS[2]
        if case == "expired":
            clock.return_value = 15
        if case == "revoked":
            executor.revoke()

    ai.chat.side_effect = chat
    app.event_bus.subscribe(EventType.TOOL_STARTED, before_effect)
    app.start()
    try:
        if case in _UNRESOLVED:
            first = app.submit(_UNRESOLVED[case], timeout=8)
            answer, status = first.result(timeout=12)
            assert answer == "Choose one command: demo note or demo star."
            assert (status.status, status.reason, status.completed, status.uncertain) == (
                "success", "ok", 0, 0,
            )
            assert ai.chat.call_count == 1
            assert not hosts and not children and executor.plan is None
            assert not marker.effects
            approval.assert_not_called()
        ticket = app.submit(command, timeout=8)
        if case in _UNRESOLVED:
            assert ticket.request_id != first.request_id
        reply, outcome = ticket.result(timeout=12)
    finally:
        assert app.stop(timeout=5)
    host, = hosts
    expected = {"worker_denied": "DENIED", "lost": "UNKNOWN"}.get(case, "CONFIRMED")
    if case == "wrong_offer":
        expected = "DENIED"
        assert host.grants == 0 and ai.chat.call_count == 1
        host.receive.assert_called_once_with(_native_grant.model.frame(
            b"?", request=bytes.fromhex(ticket.request_id), call=host.identity[16:], operation=2,
        ))
    if case in _FINAL_FAULTS:
        expected = "UNKNOWN"
        assert ai.chat.call_count == host.grants == 1
    assert host.outcome() == expected
    canonical = _MOCK_PLAN.replace(b'"mark"', b'"' + step.encode() + b'"')
    if expected == "CONFIRMED":
        assert executor._proposal.canonical == canonical
        assert executor._proposal.operation == operation
        assert executor._proposal.request == ticket.request_id
        assert executor._proposal.expires == 15
    else:
        assert host.confirmed_plan is None
    assert (executor.plan is None) == (expected != "CONFIRMED")
    assert children[ticket.request_id].poll() == 0 and not isolation.cleanup_pending(ticket.request_id)
    assert list(children) == [ticket.request_id]
    if expected != "CONFIRMED" or case == "tampered":
        approval.assert_not_called()
    else:
        approval.assert_called_once_with("ai", "fixture_marker", {"step": step})
    assert marker.effects == ([step] if case in ("approved", "flag", "replay", "unknown", "ambiguous") else [])
    assert outcome.completed == len(marker.effects) and outcome.uncertain == 0
    if case in ("approved", "flag", "unknown", "ambiguous"):
        assert (reply, outcome.status, outcome.reason) == ("marked", "success", "ok")
    else:
        assert reply is None and outcome.reason == ("deadline" if case == "late" else "denied")
        assert outcome.status == ("partial" if case == "replay" else "failed")


_MOCK_STEP = b'{"tool":"fixture_marker","arguments":{"step":"mark"}}'
_MOCK_PLAN = b'{"version":1,"steps":[' + _MOCK_STEP + b']}'


@pytest.mark.parametrize("raw", [
    _MOCK_PLAN.replace(b'1', b'true'),
    _MOCK_PLAN.replace(b'1', b'1.0'),
    _MOCK_PLAN.replace(b'1', b'2'),
    _MOCK_PLAN.replace(b'1', b'2,"version":1'),
    _MOCK_PLAN.replace(b'"step"', br'"st\u0065p":"other","step"'),
    _MOCK_PLAN.replace(_MOCK_STEP, b''),
    _MOCK_PLAN.replace(_MOCK_STEP, _MOCK_STEP + b',' + _MOCK_STEP),
    _MOCK_PLAN.replace(b'fixture_marker', b'unknown'),
    _MOCK_PLAN.replace(b'"mark"', b'"other"'),
    _MOCK_PLAN.replace(b'"mark"', b'"mark","extra":null'),
    _MOCK_PLAN.replace(b'"tool"', b'"request":"fake","tool"'),
    _MOCK_PLAN + b'{}',
    _MOCK_PLAN + b'\xff',
    _MOCK_PLAN.ljust(257),
])
def test_invalid_mock_plan_is_not_a_proposal(raw):
    from tests._marker_plan import Plan, ToolPermissionDenied

    with pytest.raises(ToolPermissionDenied, match="^Invalid fixture plan$"):
        Plan.parse(raw, "fixture", b"host", 1, 15)



@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
@pytest.mark.parametrize("transcript,code,plan,result", [
    (b"demo note\nyes\n", 0, "mark", "Memory only: mark once."),
    (b"demo star\r\nyes\r\n", 0, "flag", "Memory only: flag once."),
    (b"demo note\nno\n", 1, "mark", "Declined. No effect."),
    (b"demo star\nyes", 1, "flag", "Declined. No effect."),
    (b"demo note\nyes extra\n", 1, "mark", "Declined. No effect."),
    (b"demo note yes\nyes\n", 2, None, "No plan."),
    (b"demo note or demo star\n", 2, None, "No plan."),
    (b"private" * 12 + b"\n", 2, None, "No plan."),
    (b"", 2, None, "No plan."),
])
def test_marker_demo_transcript(transcript, code, plan, result):
    import subprocess

    run = subprocess.run([sys.executable, "-B", "-m", "tests.marker_demo"],
                         input=transcript, capture_output=True, timeout=30)
    output = run.stdout.decode("ascii")
    assert (run.returncode, run.stderr) == (code, b""), output
    assert result in output and "private" not in output
    assert output.count("Plan:") == output.count("Confirm within") == int(plan is not None)
    if plan:
        assert f"fixture_marker(step={plan})" in output
    assert output.count("Memory only:") == int(code == 0)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
def test_marker_demo_open_pipe_without_confirmation():
    import subprocess

    with subprocess.Popen([sys.executable, "-B", "-m", "tests.marker_demo"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as child:
        try:
            child.stdin.write(b"demo note\n")
            child.stdin.flush()
            assert child.wait(timeout=30) == 1
            output = child.stdout.read()
            assert b"Confirm within" in output and b"Declined. No effect." in output
            assert b"Memory only:" not in output and not child.stderr.read()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
def test_private_marker_bundle(tmp_path):
    import os
    import subprocess
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile
    from tests._marker_bundle import build

    raw = build()
    assert sha256(raw).hexdigest() == "80d861a867f114db9afc83e062871c2f8fc413dd20a43e4db68f1dfc1eae6102"
    root = tmp_path / "clean extraction"
    scratch = tmp_path / "worker scratch"
    scratch.mkdir()
    with ZipFile(BytesIO(raw)) as archive:
        assert archive.testzip() is None
        archive.extractall(root)

    def snapshot():
        return {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
                for p in root.rglob("*") if p.is_file()}

    before = snapshot()
    manifest = (root / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
    assert manifest[0] == "Source 996e2d9344a88ad92aeac04c31fc80bc1e1da0af"
    assert manifest[1:] == [f"{digest}  {name}" for name, digest in sorted(before.items())
                            if name != "MANIFEST.txt"]
    env = {**os.environ, **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(scratch))}
    for data, code, expected in (
        (b"demo note\nyes\n", 0, b"Memory only: mark once."),
        (b"demo star\nno\n", 1, b"Declined. No effect."),
        (b"demo note yes\n", 2, b"No plan."),
    ):
        run = subprocess.run([sys.executable, "-I", "-S", "-B", "run_demo.py"],
                             input=data, capture_output=True, cwd=root, env=env, timeout=30)
        assert (run.returncode, run.stderr) == (code, b""), run.stdout
        assert expected in run.stdout and run.stdout.count(b"Memory only:") == int(code == 0)
        assert not list(scratch.iterdir()) and snapshot() == before


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native marker profile")
def test_marker_preflight_before_platform(tmp_path, monkeypatch):
    import json
    from gideon.ai.factory import AIFactory, MarkerUnavailable
    from gideon.config.manager import ConfigManager
    from gideon.core import assistant

    platform = Mock(side_effect=AssertionError("Platform reached during marker preflight"))
    monkeypatch.setattr(assistant.PlatformFactory, "create", platform)
    path = tmp_path / "fixture.json"
    section = {"provider": "synthetic", "model": "marker", "strict_shutdown": True}

    def config(**changes):
        path.write_text(json.dumps({"ai": {**section, **changes}}), encoding="utf-8")
        return ConfigManager(path)

    with pytest.raises(MarkerUnavailable):
        assistant.Gideon(config=config(), queued=True)
    with pytest.raises(MarkerUnavailable):
        AIFactory.create_client("synthetic", "marker", queued=True, strict_shutdown=True)

    for settings, queued, injected in (
        ({}, False, None), ({}, True, object()), ({"strict_shutdown": False}, True, object()),
        ({"strict_shutdown": False}, True, None), ({"strict_shutdown": 1}, True, None),
        ({"api_key": "fixture"}, True, None), ({"api_key": None}, True, None),
        ({"provider": "Synthetic"}, True, None), ({"model": " marker "}, True, None),
    ):
        with pytest.raises(ValueError) as error:
            assistant.Gideon(config=config(**settings), queued=queued, ai=injected)
        assert not isinstance(error.value, MarkerUnavailable)
    with pytest.raises(ValueError, match="Unsupported synthetic"):
        assistant.Gideon(config={"ai.provider": "synthetic"}, ai=object())
    platform.assert_not_called()


@pytest.mark.parametrize("queued,strict,key", [
    (True, False, None), (False, True, None), (1, True, None),
    (True, 1, None), (True, True, ""), (True, True, "fixture"),
])
def test_marker_factory_rejects_inexact_profile(queued, strict, key):
    from gideon.ai.factory import AIFactory

    with pytest.raises(ValueError, match="Invalid synthetic marker profile"):
        AIFactory.create_client("synthetic", "marker", key, queued=queued, strict_shutdown=strict)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native marker exchange")
@pytest.mark.parametrize("case", [
    "note", "star", "operation", "request", "call", "payload", "early", "late", "exit",
])
def test_closed_marker_exchange(tracked, monkeypatch, case):
    from gideon.ai import _marker_exchange as marker

    make, children, _ = tracked
    clock = Mock(return_value=0)
    queue = make(workers=1, clock=clock)
    instance = agent()
    observed = []
    command = "demo star" if case == "star" else "demo note"
    wait = isolation._wait

    if case == "early":
        ready = isolation._sdk_marker_ready

        def expire(stream):
            clock.return_value = 2
            return ready(stream)

        monkeypatch.setattr(isolation, "_sdk_marker_ready", expire)

    # Remaining faults at the host read boundary, after a real guarded exit.
    def observe(child, seconds):
        exited = wait(child, seconds)
        if exited and child.stdin.closed and not observed:
            if case == "late":
                clock.return_value = 2
            elif case == "exit":
                child.returncode = 2
            elif case in ("operation", "request", "call", "payload"):
                read = child.stdout.read

                def corrupt(size):
                    data = read(size)
                    if size == 27 and case != "payload":
                        offset = {"operation": 2, "request": 3, "call": 19}[case]
                        return data[:offset] + bytes([data[offset] ^ 3]) + data[offset + 1:]
                    return data.replace(b'"mark"', b'"flag"') if case == "payload" else data

                monkeypatch.setattr(child.stdout, "read", corrupt)
        return exited

    monkeypatch.setattr(isolation, "_wait", observe)

    def chat(**_):
        observed.append(marker.queued_marker(command))
        isolation.checkpoint()
        if observed[-1][1] is None:
            raise isolation.ProviderError("Marker unconfirmed")
        return "finished"

    instance._ai.chat.side_effect = chat
    ticket = queue.submit(instance, command, timeout=2)
    reply, outcome = ticket.result(timeout=6)
    expected = "ok" if case in ("note", "star") else "provider_failure"
    assert outcome.reason == ("deadline" if case in ("early", "late") else expected)
    assert instance._ai.chat.call_count == 1
    child, = children.values()
    assert child.poll() is not None and child.stdin.closed and child.stdout.closed
    assert not isolation.cleanup_pending(ticket.request_id)
    (execution, proposal), = observed
    if case in ("note", "star"):
        assert execution is isolation.Execution.CONFIRMED
        assert proposal.request == ticket.request_id and len(bytes.fromhex(proposal.call)) == 8
        assert proposal.operation == (2 if case == "star" else 1)
        assert proposal.canonical == (_MOCK_PLAN.replace(b'"mark"', b'"flag"')
                                      if case == "star" else _MOCK_PLAN)
    else:
        expected = isolation.Execution.NOT_SENT if case == "early" else isolation.Execution.UNKNOWN
        assert execution is expected and proposal is None


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native marker review")
@pytest.mark.parametrize("case", [
    "ok", "request", "call", "canonical", "changed", "truthy", "expired", "revoked",
    "scope_exit", "cancelled",
])
def test_v4_request_bound_permit(tracked, monkeypatch, case):
    from contextvars import copy_context
    from copy import copy
    from dataclasses import replace
    from gideon.ai import _marker_exchange as marker
    from gideon.ai.tool_call import ToolCall
    from gideon.permissions import Permit

    make, children, _ = tracked
    queue = make(workers=1)
    instance = agent()
    effects = []
    confirm = Mock(return_value=1 if case == "truthy" else True)
    clock = Mock(return_value=10)
    monkeypatch.setattr(marker, "_review_time", clock)

    def chat(**_):
        with marker.review_marker("demo star") as (state, review):
            assert state is isolation.Execution.CONFIRMED
            plan = review.proposal
            candidate = plan
            call = ToolCall("fixture_marker", {"step": "flag"}, plan.call)
            if case == "request":
                candidate = replace(plan, request="other")
            if case == "canonical":
                candidate = replace(plan, operation=1, canonical=_MOCK_PLAN)
            if case == "call":
                call = replace(call, call_id="other")
            permit = review.authorize(candidate, call, confirm)
            assert copy(review).authorize(plan, call, confirm) is None
            if case in ("request", "canonical", "call", "truthy"):
                assert permit is None
            else:
                assert isinstance(permit, Permit) and permit.valid()
                if case == "changed":
                    call.arguments["step"] = "mark"
                if case == "expired":
                    clock.return_value = 15
                if case == "revoked":
                    review.revoke()
                if case == "cancelled":
                    queue.cancel(plan.request)
                if case == "scope_exit":
                    context = copy_context()
                elif permit.consume():
                    effects.append(call.arguments["step"])
                if case != "scope_exit":
                    assert not copy(permit).consume()
        if case == "scope_exit":
            assert not context.run(permit.consume)
        with pytest.raises(ValueError):
            with marker.review_marker("demo star"):
                pytest.fail("Unexpected second review")
        return "checked"

    instance._ai.chat.side_effect = chat
    ticket = queue.submit(instance, "demo star", timeout=8)
    reply, outcome = ticket.result(timeout=10)
    assert (reply, outcome.reason) == ((None, "cancelled") if case == "cancelled"
                                       else ("checked", "ok"))
    assert list(children) == [ticket.request_id] and children[ticket.request_id].poll() == 0
    assert effects == (["flag"] if case == "ok" else [])
    if case in ("request", "canonical", "call"):
        confirm.assert_not_called()
    else:
        confirm.assert_called_once_with("ai", "fixture_marker", {"step": "flag"})
