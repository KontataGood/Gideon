"""Opt-in, single-use process boundary for the synthetic provider only."""

import os
import re
import select
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from secrets import token_hex
from threading import Lock
from time import monotonic

from gideon.ai._synthetic_worker import (
    ERROR_SAMPLE, FRAME_LIMIT, SAMPLES, failure_frame, read_text, text_frame,
)
from gideon.ai.transport import ProviderError, ProviderTimeout
from gideon.core.request_control import (
    RequestCancelled, RequestTimedOut, checkpoint, current_request_id, transport_timeout,
)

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


class ChildExitUnconfirmed(ProviderError):
    """The supervisor still owns the original child."""


_guard = Lock()
_pending: dict[str, "_Retained"] = {}
_active: set[str] = set()


class _Retained:
    def __init__(self, child):
        self.child = child
        self.lock = Lock()
        self.attempts = 2


def cleanup_pending(uid: str) -> bool:
    with _guard:
        return uid in _pending


def confirm_exit(uid: str, budget: float = 0) -> bool:
    """Only observe the retained handle. Never send another signal."""
    with _guard:
        entry = _pending.get(uid)
    if entry is None:
        return True
    if not entry.lock.acquire(blocking=False):
        return False
    try:
        if entry.child.poll() is None:
            if not entry.attempts or budget <= 0:
                return False
            entry.attempts -= 1
            if not _wait(entry.child, min(0.05, budget)):
                return False
        with _guard:
            if _pending.get(uid) is entry:
                del _pending[uid]
            return uid not in _pending
    except OSError:
        return False
    finally:
        entry.lock.release()


def _finish(child):
    if child.poll() is not None:
        return "exited"
    if _wait(child, 0.05):
        return "grace"
    for action, timeout in (("terminate", 0.2), ("kill", 0.5)):
        try:
            getattr(child, action)()
        except OSError:
            # A failed signal says nothing about a concurrent exit. Observe
            # the same handle for this stage's existing budget before escalation.
            if _wait(child, timeout):
                return "exited"
            continue
        if _wait(child, timeout):
            return action
    raise ChildExitUnconfirmed("Synthetic child exit unconfirmed.")


def _valid_reply(frame: bytes, identity: bytes) -> bool:
    return (type(frame) is bytes and len(frame) <= FRAME_LIMIT
            and identity.startswith(b"echo ") and frame == b"v2 ok " + identity + b"\n")


def _admit_linux(child, deadline):
    """Only the synchronous spawning thread conducts this handshake."""
    for marker in (b"A", b"R"):
        while True:
            checkpoint()
            left = deadline - monotonic()
            if left <= 0:
                return False
            if select.select([child.stdout], [], [], min(left, 0.02))[0]:
                break
        checkpoint()
        if monotonic() >= deadline:
            return False
        if child.stdout.read(1) != marker:
            raise ProviderError("Synthetic protection unavailable.")
        if marker == b"A":
            checkpoint()
            if monotonic() >= deadline:
                return False
            child.stdin.write(b"G")
            child.stdin.flush()
    return True


def supervise_synthetic(request_id: str, *, mode: str, timeout: float,
                        guarded: bool = False) -> Result:
    """Never accepts a command, path, PID, model input or provider credentials."""
    if type(mode) is not str or mode not in ("echo", "stall"):
        raise ValueError("Unknown synthetic mode.")
    return _run(request_id, mode, timeout, guarded, None)


def probe_text(request_id: str, *, sample: int, timeout: float) -> Result:
    """Exercise the guarded fixture by index. No caller-provided text accepted."""
    if type(sample) is not int or not 0 <= sample < len(SAMPLES):
        raise ValueError("Unknown synthetic sample.")
    return _run(request_id, "text", timeout, True, SAMPLES[sample])


class TextStatus(Enum):
    SUCCESS = "success"
    ERROR = "error"
    CANCELLED = "cancelled"
    DEADLINE = "deadline"


class Execution(Enum):
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"
    CONFIRMED = "confirmed"


@dataclass(frozen=True, slots=True)
class TextResult:
    status: TextStatus
    execution: Execution

    def __post_init__(self):
        if not isinstance(self.status, TextStatus) or not isinstance(self.execution, Execution):
            raise ValueError("Invalid text outcome.")
        if self.status is TextStatus.SUCCESS and self.execution is not Execution.CONFIRMED:
            raise ValueError("Unconfirmed text success.")


@dataclass
class _Attempt:
    offline_sdk: bool = False
    execution: Execution = Execution.NOT_SENT
    before_post: Callable[[], bool] | None = None


def queued_text(*, simulate_error: bool = False, offline_sdk: bool = False,
                hold_sdk: bool = False) -> TextResult:
    """Synthetic queue port. The worker cannot declare host cancellation or expiry."""
    from gideon.core.request_queue import in_queue_request

    uid = current_request_id()
    if (uid is None or not in_queue_request() or type(simulate_error) is not bool
            or type(offline_sdk) is not bool or type(hold_sdk) is not bool
            or (hold_sdk and (not offline_sdk or simulate_error))):
        raise ValueError("Expected a queued synthetic scenario.")
    attempt = _Attempt(offline_sdk=offline_sdk)
    sample = ERROR_SAMPLE if simulate_error else SAMPLES[1 if hold_sdk else 0]
    try:
        result = _run(uid, "text", 3, True, sample, attempt)
    except ChildExitUnconfirmed:
        raise  # retain the supervisor quarantine contract
    except RequestCancelled:
        status = TextStatus.CANCELLED
    except RequestTimedOut:
        status = TextStatus.DEADLINE
    except (OSError, ProviderError):
        status = TextStatus.ERROR
    else:
        status = {"ok": TextStatus.SUCCESS, "deadline": TextStatus.DEADLINE}.get(
            result.status, TextStatus.ERROR)
    return TextResult(status, attempt.execution)


def _run(request_id, mode, timeout, guarded, sample, attempt=None):
    if type(guarded) is not bool:
        raise ValueError("Invalid protection option.")
    if guarded and sys.platform not in ("linux", "win32"):
        raise ProviderError("Synthetic protection unavailable.")
    if type(request_id) is not str or not re.fullmatch("[0-9a-f]{32}", request_id):
        raise ValueError("Invalid request ID.")
    if type(timeout) not in (int, float) or not 0 < timeout <= 3:
        raise ValueError("Invalid timeout.")
    with _guard:
        if _pending or request_id in _active:
            raise ProviderError("Synthetic provider quarantined or request active.")
        _active.add(request_id)
    try:
        return _supervise(request_id, mode, timeout, guarded, sample, attempt)
    finally:
        with _guard:
            _active.remove(request_id)


def _sdk_marker_ready(stream):
    if sys.platform == "win32":
        import _winapi
        import msvcrt
        return _winapi.PeekNamedPipe(msvcrt.get_osfhandle(stream.fileno()), 0)[0] > 0
    return bool(select.select([stream], [], [], 0)[0])


def _supervise(request_id, mode, timeout, guarded, sample, attempt):
    uid = request_id.encode("ascii")
    call = token_hex(8).encode("ascii")
    identity = b" ".join((mode.encode("ascii"), uid, call))
    frame = (b"v2 " + identity + b"\n" if sample is None
             else text_frame(b"text", uid, call, sample))
    active = current_request_id()
    if active is not None and active != request_id:
        raise ValueError("Request ID mismatch.")
    deadline = monotonic() + transport_timeout(timeout)
    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    checkpoint()
    offline_sdk = attempt is not None and attempt.offline_sdk
    gate = attempt.before_post if offline_sdk else None
    if gate is not None:
        frame = b"gate-v1\n" + frame + b"\n"
    windows = guarded and sys.platform == "win32"
    if windows:
        from gideon.ai._windows_job import _JobChild
        child = _JobChild(offline_sdk=offline_sdk)
    else:
        args = [str(_WORKER)]
        if guarded:
            args = [str(_WORKER.with_name("_linux_guard.py")), str(os.getpid()), "--supervised"]
            if offline_sdk:
                args.append("--offline-sdk")
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", *args], env=env, close_fds=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    status = "deadline"
    try:
        if windows:
            if not child.start():
                raise ProviderError("Synthetic Job membership unavailable.")
            admitted = True
        else:
            admitted = not guarded or _admit_linux(child, deadline)
        checkpoint()
        if mode == "marker" and guarded and admitted:
            from gideon.ai._marker_exchange import _exchange
            status = _exchange(child, uid, call, deadline, attempt)
        elif admitted and monotonic() < deadline:
            if attempt is not None:
                attempt.execution = Execution.UNKNOWN
            if child.stdin.write(frame) != len(frame):
                raise ProviderError("Incomplete synthetic dispatch.")
            if gate is not None or mode == "stall":
                child.stdin.flush()  # EOF releases the worker on owner loss or cleanup.
            else:
                child.stdin.close()
            while True:
                checkpoint()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                if gate is not None and _sdk_marker_ready(child.stdout):
                    if child.stdout.read(1) != b"?":
                        raise ProviderError("Invalid SDK checkpoint.")
                    checkpoint()
                    allowed = gate() is True
                    gate = None
                    checkpoint()
                    if allowed and monotonic() < deadline:
                        child.stdin.write(b"Y")
                    child.stdin.close()
                    continue
                if _wait(child, min(remaining, 0.02)):
                    if gate is not None:
                        raise ProviderError("Missing SDK checkpoint.")
                    if sample is None:
                        reply = child.stdout.read(FRAME_LIMIT + 1)
                        valid = (child.returncode == 0 and _valid_reply(reply, identity)
                                 and child.stdout.read(1) == b"")
                    else:
                        header = child.stdout.readline(FRAME_LIMIT + 1)
                        if sample == ERROR_SAMPLE:
                            valid = (child.returncode == 0 and header == failure_frame(uid, call)
                                     and child.stdout.read(1) == b"")
                        else:
                            expected = SAMPLES[1] if offline_sdk else sample
                            valid = (child.returncode == 0 and
                                     read_text(header, child.stdout, b"done") == (uid, call, expected))
                    if monotonic() < deadline:
                        if valid and attempt is not None:
                            attempt.execution = Execution.CONFIRMED
                        if valid:
                            status = "error" if sample == ERROR_SAMPLE else "ok"
                        else:
                            status = "invalid"
                    break
    except BrokenPipeError:
        raise ProviderError("Synthetic pipe closed.") from None
    finally:
        if not windows or child.attached:
            shutdown = _cleanup(child, request_id)
    checkpoint()
    return Result(request_id, status, shutdown)


def _cleanup(child, request_id):
    try:
        if not child.stdin.closed:
            child.stdin.close()
    finally:
        try:
            child.stdout.close()
        finally:
            try:
                shutdown = _finish(child)
            except (OSError, ChildExitUnconfirmed):
                with _guard:
                    _pending[request_id] = _Retained(child)
                raise ChildExitUnconfirmed("Synthetic child exit unconfirmed.") from None
    return shutdown


def queued_synthetic(*, mode: str, guarded: bool = False) -> str:
    """Offline provider entry point. No prompt or tool data crosses the pipe."""
    uid = current_request_id()
    if uid is None:
        raise RuntimeError("Active request required.")
    result = supervise_synthetic(uid, mode=mode, timeout=3, guarded=guarded)
    if result.status == "deadline":
        raise ProviderTimeout("Synthetic provider timeout.")
    if result.status != "ok":
        raise ProviderError("Invalid synthetic response.")
    return result.status
