"""Opt-in, single-use process boundary for the synthetic provider only."""

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from gideon.ai.transport import ProviderError, ProviderTimeout
from gideon.core.request_control import checkpoint, current_request_id, transport_timeout

_WORKER = Path(__file__).with_name("_synthetic_worker.py").resolve()


@dataclass(frozen=True)
class Result:
    request_id: str
    status: str
    shutdown: str


def _wait(child, seconds):
    try:
        child.wait(timeout=seconds)
        return True
    except subprocess.TimeoutExpired:
        return False


def _finish(child):
    if child.poll() is not None:
        return "exited"
    if _wait(child, 0.05):
        return "grace"
    child.terminate()
    if _wait(child, 0.2):
        return "terminate"
    child.kill()
    if not _wait(child, 0.5):
        raise RuntimeError("Synthetic child exit unconfirmed.")
    return "kill"


def _valid_reply(frame: bytes, uid: bytes) -> bool:
    return len(frame) <= 64 and frame == b"v1 ok " + uid + b"\n"


def supervise_synthetic(request_id: str, *, mode: str, timeout: float) -> Result:
    """Never accepts a command, path, PID, model input or provider credentials."""
    if type(request_id) is not str or not re.fullmatch("[0-9a-f]{32}", request_id):
        raise ValueError("Invalid request ID.")
    if type(mode) is not str or mode not in ("echo", "stall"):
        raise ValueError("Unknown synthetic mode.")
    if type(timeout) not in (int, float) or not 0 < timeout <= 3:
        raise ValueError("Invalid timeout.")
    uid = request_id.encode("ascii")
    frame = b"v1 " + mode.encode("ascii") + b" " + uid + b"\n"
    active = current_request_id()
    if active is not None and active != request_id:
        raise ValueError("Request ID mismatch.")
    deadline = monotonic() + transport_timeout(timeout)
    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    checkpoint()
    child = subprocess.Popen(
        [sys.executable, "-I", "-S", str(_WORKER)], env=env, close_fds=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    status = "deadline"
    try:
        checkpoint()
        if monotonic() < deadline:
            with child.stdin:
                child.stdin.write(frame)
            while True:
                checkpoint()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                if _wait(child, min(remaining, 0.02)):
                    reply = child.stdout.read(65)
                    if monotonic() < deadline:
                        status = "ok" if child.returncode == 0 and _valid_reply(reply, uid) else "invalid"
                    break
    finally:
        try:
            child.stdin.close()
        finally:
            try:
                shutdown = _finish(child)
            finally:
                child.stdout.close()
    checkpoint()
    return Result(request_id, status, shutdown)


def queued_synthetic(*, mode: str) -> str:
    """Offline provider entry point. No prompt or tool data crosses the pipe."""
    uid = current_request_id()
    if uid is None:
        raise RuntimeError("Active request required.")
    result = supervise_synthetic(uid, mode=mode, timeout=3)
    if result.status == "deadline":
        raise ProviderTimeout("Synthetic provider timeout.")
    if result.status != "ok":
        raise ProviderError("Invalid synthetic response.")
    return result.status
