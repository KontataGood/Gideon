"""Fixed Linux CI worker. Only arm the executing child, never the host."""
import ctypes
import os
import select
import signal
import sys
import time


def _arm(prctl):
    # PR_SET_PDEATHSIG and PR_GET_PDEATHSIG. Zero unused variadic arguments.
    zero = ctypes.c_ulong(0)
    if prctl(1, ctypes.c_ulong(signal.SIGKILL), zero, zero, zero) != 0:
        return False
    installed = ctypes.c_int()
    return (prctl(2, ctypes.byref(installed), zero, zero, zero) == 0
            and installed.value == signal.SIGKILL)


def _admitted(parent, arm, get_parent, announce, receive):
    # The creator may already have died before prctl. By contract only that thread
    # can grant admission after it observes readiness on this private pipe.
    if not arm() or get_parent() != parent:
        return False
    announce()
    return receive() == b"G" and get_parent() == parent


def _receive():
    if not select.select([0], [], [], 3)[0]:
        return b""
    return os.read(0, 2)


if __name__ == "__main__":
    supervised = sys.argv[2:] in (["--supervised"], ["--supervised", "--offline-sdk"])
    if sys.platform != "linux" or (len(sys.argv) != 2 and not supervised):
        sys.exit(2)
    expected = int(sys.argv[1])  # comparison only, never a signal target
    prctl = ctypes.CDLL(None).prctl
    prctl.argtypes = [ctypes.c_int]
    prctl.restype = ctypes.c_int
    if expected <= 0 or not _admitted(expected, lambda: _arm(prctl), os.getppid,
                                      lambda: os.write(1, b"A"), _receive):
        sys.exit(2)
    os.write(1, b"R")
    if supervised:
        import runpy
        from pathlib import Path

        # Same process, same credentials, no exec or second child.
        del sys.argv[1:3]
        runpy.run_path(str(Path(__file__).with_name("_synthetic_worker.py")), run_name="__main__")
        sys.exit(2)
    time.sleep(5)  # deliberately ignore IPC, finite independent backstop
    sys.exit(4)
