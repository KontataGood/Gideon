import os
import select
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from gideon.ai import _linux_guard as guard


@pytest.mark.parametrize("calls", [[-1], [0, -1], [0, 0]])
def test_prctl_failure_or_wrong_readback(calls):
    assert not guard._arm(Mock(side_effect=calls))


@pytest.mark.parametrize("armed, parents, grant", [
    (False, [], b"G"), (True, [42], b"G"), (True, [41, 42], b"G"),
    (True, [41], b""), (True, [41], b"GG"),
])
def test_no_admission_on_owner_race(armed, parents, grant):
    ready, receive = Mock(), Mock(return_value=grant)
    assert not guard._admitted(41, lambda: armed, Mock(side_effect=parents), ready, receive)
    if not armed or parents[0] != 41:
        ready.assert_not_called()
        receive.assert_not_called()


def _expect(child, byte):
    assert select.select([child.stdout], [], [], 3)[0]
    assert child.stdout.read(1) == byte


def _owner(children, phase):
    child = subprocess.Popen(
        [sys.executable, "-I", "-S", str(Path(guard.__file__).resolve()), str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        close_fds=True, env={}, bufsize=0,
    )
    children.append(child)
    _expect(child, b"A")
    if phase == "invalid":
        child.stdin.write(b"X")
        assert child.wait(timeout=2) == 2
    elif phase == "running":
        child.stdin.write(b"G")
        _expect(child, b"R")
        assert child.poll() is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent death signal")
@pytest.mark.parametrize("phase", ["armed", "running", "invalid"])
def test_creator_exit(phase):
    children = []
    try:
        # Shutdown joins the sole creating thread. The observer retains both pipes.
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(_owner, children, phase).result()
        child, = children
        assert not child.stdin.closed
        expected = 2 if phase == "invalid" else -signal.SIGKILL
        assert child.wait(timeout=2) == expected
        assert child.stdout.read() == b""
    finally:
        for child in children:
            try:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)
            finally:
                child.stdin.close()
                child.stdout.close()
