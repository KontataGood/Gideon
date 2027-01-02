"""Private pytest harness. No changes to production worker selection."""

import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from time import monotonic

from gideon.ai import isolation
from tests import _grant_model as model


def _launch(folder):
    # Run byte-for-byte guard code with its fixed sibling in a fresh test directory.
    name = "_windows_job.py" if sys.platform == "win32" else "_linux_guard.py"
    guard = folder / name
    shutil.copyfile(Path(isolation.__file__).with_name(name), guard)
    shutil.copyfile(model.__file__, folder / "_synthetic_worker.py")
    if sys.platform == "win32":
        return runpy.run_path(str(guard))["_JobChild"]()
    return subprocess.Popen(
        [sys.executable, "-I", "-S", str(guard), str(os.getpid()), "--supervised"],
        env={}, close_fds=True, bufsize=0, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def exchange(folder, host, before_grant, drop):
    uid = isolation.current_request_id()
    deadline = monotonic() + isolation.transport_timeout(8)
    windows = sys.platform == "win32"
    folder.mkdir()
    child = _launch(folder)

    def left():
        isolation.checkpoint()
        value = deadline - monotonic()
        if value <= 0:
            raise isolation.RequestTimedOut()
        return value

    def send(data):
        left()
        if child.stdin.write(data) != len(data):
            raise EOFError
        child.stdin.flush()

    def receive():
        data = bytearray()
        while len(data) < model.FRAME.size:
            pause = min(.01, left())
            if isolation._sdk_marker_ready(child.stdout):
                part = child.stdout.read(model.FRAME.size - len(data))
                if not part:
                    raise EOFError
                data.extend(part)
            elif isolation._wait(child, pause):
                raise EOFError
        return bytes(data)

    try:
        if not (child.start() if windows else isolation._admit_linux(child, deadline)):
            raise RuntimeError("Native guard unavailable")
        if isolation._wait(child, 0):
            raise RuntimeError("Premature exit")
        send(host.identity)
        send(host.receive(receive()))
        commit = receive()
        allowed = before_grant()
        left()
        grant = host.receive(commit, allowed=allowed)
        if grant is not None:
            send(grant)
        child.stdin.close()
        while not isolation._wait(child, min(.02, left())):
            pass
        left()
        result = child.stdout.read(model.FRAME.size + 1)
        if child.returncode != 0 or result != (host.record(b"=") if allowed else b""):
            raise RuntimeError("Invalid worker result")
        left()
        if allowed and not drop:
            host.receive(result, clean_exit=True)
    finally:
        host.close()
        if not windows or child.attached:
            isolation._cleanup(child, uid)
