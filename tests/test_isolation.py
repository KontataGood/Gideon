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
