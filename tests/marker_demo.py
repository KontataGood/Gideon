"""One-shot, synthetic command demo. Run only as python -B -m tests.marker_demo."""

import logging
import os
import sys
from pathlib import Path
from queue import Empty, Queue
from secrets import token_bytes
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from unittest.mock import patch

from gideon.ai import isolation
from gideon.core import assistant
from tests._grant_model import Peer
from tests._marker_plan import Marker, MarkerRegistry, PlanExecutor, expected_operation
from tests._native_grant import exchange


def _line(limit):
    # Never prefetch the next line or hold a buffered stdin lock at shutdown.
    data = bytearray()
    while len(data) <= limit:
        byte = os.read(0, 1)
        if byte == b"\n":
            return data.removesuffix(b"\r").decode("ascii", errors="replace")
        if not byte:
            break
        data.extend(byte)
    return None


def _confirm(source, name, arguments):
    if source != "ai" or name != Marker.name or arguments not in ({"step": "mark"}, {"step": "flag"}):
        return False
    print(f"Plan: fixture_marker(step={arguments['step']}) once in memory.")
    print("Confirm within 5 seconds: yes / no", flush=True)
    answer = Queue(maxsize=1)

    def read():
        try:
            answer.put(_line(8))
        except OSError:
            answer.put(None)

    # The process handles one command only. A late reader cannot approve a later plan.
    Thread(target=read, daemon=True).start()
    try:
        return answer.get(timeout=5) == "yes"
    except Empty:
        return False


class _MockAI:
    def __init__(self, command, operation):
        self.command = command
        self.operation = operation
        self.started = False

    def chat(self, *, messages, **_):
        if self.started:
            return "done"
        self.started = True
        if messages[-1] != {"role": "user", "content": self.command}:
            raise ValueError("Unexpected command")
        uid = isolation.current_request_id()
        host = Peer(host=True, request=bytes.fromhex(uid), call=token_bytes(8),
                    operation=self.operation)
        with TemporaryDirectory() as folder:
            exchange(Path(folder) / "worker", host, lambda: True, False, command=self.command)
        if isolation.cleanup_pending(uid):
            raise RuntimeError("Unconfirmed exit")
        return self.executor.propose(host, monotonic)


def main():
    if len(sys.argv) != 1 or sys.platform not in ("linux", "win32"):
        return 2
    print("Gideon simulation only. Enter demo note or demo star:", flush=True)
    command = _line(64)
    operation = expected_operation(command)
    if operation is None:
        print("No plan. Choose exactly one demo command.")
        return 2

    ai = _MockAI(command, operation)
    # Constructor overrides are confined to this standalone test process.
    with patch.object(assistant.PlatformFactory, "create", object), patch.multiple(
        assistant, ToolRegistry=MarkerRegistry, ToolExecutor=PlanExecutor,
        load_system_prompt=lambda: "Synthetic marker only",
    ):
        app = assistant.Gideon(ai=ai, config={"ai.provider": "fixture"}, queued=True,
                               confirm_tool=_confirm)
    marker = Marker()
    app.tools.register(marker)
    if app.tools.get_all() != [marker]:
        raise RuntimeError("Unexpected registry")
    ai.executor = app.tool_executor
    app.start()
    try:
        reply, outcome = app.submit(command, timeout=15).result(timeout=18)
    finally:
        if not app.stop(timeout=5):
            raise RuntimeError("Shutdown unconfirmed")
    if outcome.reason == "denied" and not marker.effects:
        print("Declined. No effect.")
        return 1
    if reply == "done" and outcome.completed == 1 and len(marker.effects) == 1:
        print(f"Memory only: {marker.effects[0]} once.")
        return 0
    raise RuntimeError("Unconfirmed result")


if __name__ == "__main__":
    # Expected refusals already have a public status. Keep lifecycle errors visible.
    logging.getLogger("gideon.diagnostics").setLevel(logging.ERROR)
    try:
        raise SystemExit(main())
    except (Exception, KeyboardInterrupt):
        print("Demo stopped. Result unconfirmed.", file=sys.stderr)
        raise SystemExit(3)
