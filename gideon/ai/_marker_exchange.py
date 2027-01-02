"""Internal queue-only v4 exchange. No factory admission or action capability."""

import os
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock, current_thread
from time import monotonic
from time import monotonic as _review_time

from gideon.ai import isolation as iso
from gideon.ai._synthetic_worker import MARKER_PLANS
from gideon.ai.tool_call import ToolCall
from gideon.permissions import Permit


@dataclass(frozen=True)
class Proposal:
    request: str
    call: str
    operation: int
    canonical: bytes


@dataclass
class _MarkerAttempt(iso._Attempt):
    command: str = ""
    proposal: Proposal | None = None


def queued_marker(command: str) -> tuple[iso.Execution, Proposal | None]:
    from gideon.core.request_queue import in_queue_request

    uid = iso.current_request_id()
    if (not in_queue_request() or uid is None or type(command) is not str
            or command not in ("demo note", "demo star")):
        raise ValueError("Expected a queued marker command.")
    attempt = _MarkerAttempt(command=command)
    try:
        result = iso._run(uid, "marker", 3, True, None, attempt)
    except iso.ChildExitUnconfirmed:
        raise
    except (OSError, iso.ProviderError, iso.RequestCancelled, iso.RequestTimedOut):
        return attempt.execution, None
    if result.status != "ok" or attempt.proposal is None:
        return attempt.execution, None
    return iso.Execution.CONFIRMED, attempt.proposal


def _exchange(child, uid, call, deadline, attempt):
    op = {"demo note": 1, "demo star": 2}[attempt.command]
    binding = b"4" + bytes([op]) + bytes.fromhex((uid + call).decode("ascii"))

    def left():
        iso.checkpoint()
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise iso.RequestTimedOut()
        return remaining

    def send(data):
        if child.stdin.write(data) != len(data):
            raise iso.ProviderError("Short marker write.")
        child.stdin.flush()

    def receive(size):
        data = bytearray()
        while len(data) < size:
            pause = min(.01, left())
            if iso._sdk_marker_ready(child.stdout):
                part = os.read(child.stdout.fileno(), size - len(data))
                if not part:
                    break
                data.extend(part)
            elif iso._wait(child, pause) and not iso._sdk_marker_ready(child.stdout):
                break
        return bytes(data)

    left()
    send(b"v4 " + attempt.command.encode("ascii") + b" " + uid + b" " + call + b"\n")
    for expected, reply in ((b"?", b"+"), (b"!", b">")):
        if receive(1 + len(binding)) != expected + binding:
            return "invalid"
        left()
        if reply == b">":
            attempt.execution = iso.Execution.UNKNOWN  # Before the irreversible write.
        send(reply + binding)
    child.stdin.close()
    while not iso._wait(child, min(.02, left())):
        pass
    left()
    # The owned child has exited. Require EOF after the exact fixed payload.
    header = child.stdout.read(1 + len(binding))
    payload = child.stdout.read(len(MARKER_PLANS[op]) + 1)
    if child.returncode != 0 or header != b"=" + binding or payload != MARKER_PLANS[op] or child.stdout.read(1):
        return "invalid"
    left()
    attempt.proposal = Proposal(uid.decode("ascii"), call.decode("ascii"), op, payload)
    return "ok"


# RequestQueue runs each job in a fresh Context. Keep only a spent ID after scope exit.
_reviewed = ContextVar("marker_reviewed", default=None)


@contextmanager
def review_marker(command):
    """Host-only scope around the exchange and the single confirmation opportunity."""
    from gideon.core.request_queue import in_queue_request

    uid = iso.current_request_id()
    if not in_queue_request() or uid is None or _reviewed.get() is not None:
        raise ValueError("Marker review unavailable.")
    _reviewed.set(uid)  # No re-entry or retransmission, including after UNKNOWN.
    execution, proposal = queued_marker(command)
    if execution is not iso.Execution.CONFIRMED or proposal is None:
        yield execution, None
        return
    review = _bind(proposal)
    try:
        yield execution, review
    finally:
        review.revoke()


@dataclass(frozen=True)
class _Review:
    proposal: Proposal
    authorize: Callable
    revoke: Callable[[], None]


def _bind(plan):
    # Copies of the review and of the permit share this one state.
    owner, start, lock = current_thread(), _review_time(), Lock()
    closed = asked = False
    step = {1: "mark", 2: "flag"}[plan.operation]

    def revoke():
        nonlocal closed
        with lock:
            closed = True

    def authorize(candidate, call, confirm) -> Permit | None:
        nonlocal asked

        def check(consume=False):
            nonlocal closed
            iso.checkpoint()
            with lock:
                if closed:
                    return False
                closed = True
                if (candidate is not plan or current_thread() is not owner
                        or _reviewed.get() != plan.request or iso.current_request_id() != plan.request
                        or plan.canonical != MARKER_PLANS[plan.operation]
                        or type(call) is not ToolCall or type(call.call_id) is not str
                        or call.call_id != plan.call or type(call.tool_name) is not str
                        or call.tool_name != "fixture_marker" or type(call.arguments) is not dict
                        or len(call.arguments) != 1 or type(next(iter(call.arguments))) is not str
                        or type(call.arguments.get("step")) is not str or call.arguments["step"] != step
                        or not start <= _review_time() < start + 5):
                    return False
                closed = consume
                return True

        with lock:
            if asked or closed:
                return None
            asked = True
        # No lock across the host callback. Never share mutable arguments with it.
        if not check() or confirm("ai", "fixture_marker", {"step": step}) is not True:
            return None
        return Permit(check, lambda: check(True)) if check() else None

    return _Review(plan, authorize, revoke)
