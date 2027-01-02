"""Internal queue-only v4 exchange. No factory admission or action capability."""

import os
from dataclasses import dataclass
from time import monotonic

from gideon.ai import isolation as iso
from gideon.ai._synthetic_worker import MARKER_PLANS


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
