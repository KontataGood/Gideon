"""Isolated observer and disposable owner. Never import into the pytest runner."""
import ctypes as c
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
from contextlib import ExitStack
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
WIN = sys.platform == "win32"
ENV = {"SystemRoot": os.environ["SystemRoot"]} if WIN else {}
SCRIPT = [sys.executable, "-I", "-S", str(Path(__file__).resolve())]


def read(stream, size):
    if WIN:
        import _winapi
        import msvcrt
        stop = monotonic() + 3
        while _winapi.PeekNamedPipe(msvcrt.get_osfhandle(stream.fileno()), 0)[0] < size:
            if monotonic() >= stop:
                raise TimeoutError("handshake")
            sleep(0.01)
    else:
        assert select.select([stream], [], [], 3)[0]
    data = os.read(stream.fileno(), size)
    assert len(data) == size
    return data


def reap(proc):
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=2)
    finally:
        proc.stdin.close()
        proc.stdout.close()


def linux_owner(running):
    child = subprocess.Popen(
        [sys.executable, "-I", "-S", str(ROOT / "gideon/ai/_linux_guard.py"), str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={}, bufsize=0)
    try:
        assert read(child.stdout, 1) == b"A"
        if running:
            child.stdin.write(b"G")
            assert read(child.stdout, 1) == b"R"
        # The child is unreaped and still owned. Never accept a numeric PID over IPC.
        with socket.socket(fileno=0) as channel:
            channel.settimeout(3)
            fd = os.pidfd_open(child.pid)
            try:
                socket.send_fds(channel, [b"H"], [fd])
            finally:
                os.close(fd)
            assert channel.recv(1) == b"X"
            os._exit(71)
    finally:
        reap(child)


def linux_observe(phase):
    # Only this disposable observer adopts its own orphan, never the runner.
    assert c.CDLL(None).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
    channel, peer = socket.socketpair()
    with channel, peer:
        channel.settimeout(5)
        owner = subprocess.Popen(SCRIPT + ["owner", phase], stdin=peer, env={})
        peer.close()
        fds = []
        try:
            data, fds, flags, _ = socket.recv_fds(channel, 1, 1)
            assert data == b"H" and len(fds) == 1 and not flags & socket.MSG_CTRUNC
            assert not select.select(fds, [], [], 0)[0]
            channel.sendall(b"X")
            assert owner.wait(timeout=2) == 71
            assert select.select(fds, [], [], 2)[0]
            status = os.waitid(os.P_PIDFD, fds[0], os.WEXITED | os.WNOHANG)
            assert status.si_code == os.CLD_KILLED and status.si_status == signal.SIGKILL
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=2)
            for fd in fds:
                try:
                    if not select.select([fd], [], [], 0)[0]:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                    if select.select([fd], [], [], 2)[0]:
                        os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG)
                except ChildProcessError:
                    pass  # already collected
                finally:
                    os.close(fd)


def windows_owner(running):
    import msvcrt
    from gideon.ai._windows_job import _Windows, _guard
    api = _Windows()
    with _guard(api) as (process, _):
        if running:
            api.input.write(b"v2 stall " + b"a" * 32 + b" " + b"b" * 16 + b"\n")
            assert read(api.output, 1) == b"R"
        os.write(1, struct.pack("<QQ", process, msvcrt.get_osfhandle(api.input.fileno())))
        assert read(sys.stdin, 1) == b"X"
        os._exit(71)


def windows_observe(phase):
    import _winapi as win
    with ExitStack() as stack:
        owner = subprocess.Popen(SCRIPT + ["owner", phase], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, env=ENV, bufsize=0)
        stack.callback(reap, owner)

        def copy(handle):
            duplicate = win.DuplicateHandle(int(owner._handle), handle, win.GetCurrentProcess(),
                                            0, False, win.DUPLICATE_SAME_ACCESS)
            stack.callback(win.CloseHandle, duplicate)
            return duplicate

        process, writer = struct.unpack("<QQ", read(owner.stdout, 16))
        child = copy(process)
        try:
            copy(writer)  # exclude EOF as an alternative cause. Never duplicate the Job.
            assert win.WaitForSingleObject(child, 0) == 258
            owner.stdin.write(b"X")
            assert owner.wait(timeout=2) == 71
            assert win.WaitForSingleObject(child, 2000) == 0
            assert win.GetExitCodeProcess(child) not in (2, 3, 4, 98)
        finally:
            if win.WaitForSingleObject(child, 0) == 258:
                win.TerminateProcess(child, 98)
                assert win.WaitForSingleObject(child, 2000) == 0


def windows_nested():
    """Only this disposable process joins the private one-process outer Job."""
    from gideon.ai._windows_job import _JobChild, _Limits, _Windows, _check
    api = _Windows()
    outer = api.create()
    try:
        limits = _Limits(flags=8, active=1)  # JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        _check(api.k.SetInformationJobObject(outer, 9, c.byref(limits), c.sizeof(limits)))
        assign = api.k.AssignProcessToJobObject
        assign.argtypes = [c.c_void_p, c.c_void_p]
        _check(assign(outer, api.win.GetCurrentProcess()))
        assert api.member(api.win.GetCurrentProcess(), outer)
        child = _JobChild()
        try:
            child.start()
        except OSError as error:
            assert not child.attached
            assert error.winerror in (5, 8, 1816), error
        else:
            raise AssertionError("unexpected worker in full outer Job")
        finally:
            if child.attached:
                child.stdin.close()
                child.stdout.close()
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)
    finally:
        api.close(outer)


if __name__ == "__main__":
    role, phase = sys.argv[1:]
    assert phase in ("armed", "running")
    if WIN and role == "nested":
        windows_nested()
    elif role == "owner":
        (windows_owner if WIN else linux_owner)(phase == "running")
    elif role == "observe":
        (windows_observe if WIN else linux_observe)(phase)
    else:
        raise ValueError("unknown role")
