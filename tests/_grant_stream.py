"""Owned stream fixture for the proposed grant exchange. No native worker mode."""

import socket
from multiprocessing import get_context
from time import monotonic

from tests._grant_model import FRAME, Peer, frame


def _left(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _send(sock, data, deadline):
    for start in range(0, len(data), 11):
        sock.settimeout(_left(deadline))
        sock.sendall(data[start:start + 11])


def _read(sock, deadline):
    data = bytearray()
    while len(data) < FRAME.size:
        sock.settimeout(_left(deadline))
        try:
            chunk = sock.recv(min(7, FRAME.size - len(data)))
        except TimeoutError:
            # Timer granularity can differ from monotonic(). Never renew the budget.
            _left(deadline)
            continue
        if not chunk:
            raise EOFError
        data.extend(chunk)
    _left(deadline)
    return bytes(data)


def _worker(sock, deadline, fault):
    with sock:
        peer = Peer(host=False)
        _send(sock, frame(b"?"), deadline)
        commit = peer.receive(_read(sock, deadline))
        if fault == "early":
            _send(sock, commit[:-1], deadline)
            return
        _send(sock, commit, deadline)
        result = peer.receive(_read(sock, deadline))
        assert peer.writes == 1
        if fault in ("short", "stall"):
            _send(sock, result[:-1], deadline)
            if fault == "stall":
                # No more bytes or EOF until the parent abandons the exchange.
                sock.settimeout(10)
                assert sock.recv(1) == b""
        else:
            _send(sock, result + (b"x" if fault == "extra" else b""), deadline)


def exchange(fault):
    host = Peer(host=True)
    local, remote = socket.socketpair()
    with local, remote:
        deadline = monotonic() + 6
        child = get_context("spawn").Process(target=_worker, args=(remote, deadline, fault))
        child.start()
        try:
            remote.close()
            try:
                _send(local, host.receive(_read(local, deadline)), deadline)
                commit = _read(local, deadline)
                _left(deadline)
                _send(local, host.receive(commit, allowed=True), deadline)
                result = _read(local, deadline)
                local.settimeout(_left(deadline))
                if local.recv(1):
                    return "trailing", host.outcome()
                child.join(_left(deadline))
                _left(deadline)
                if child.exitcode != 0:
                    raise RuntimeError("Unconfirmed fixture exit")
                host.receive(result, clean_exit=True)
                return "complete", host.outcome()
            except EOFError:
                return "truncated", host.outcome()
            except TimeoutError:
                assert monotonic() >= deadline
                return "deadline", host.outcome()
        finally:
            host.close()
            local.close()
            child.join(2)
            if child.is_alive():
                child.kill()
                child.join(3)
            code = child.exitcode
            child.close()
            assert code == 0, "Fixture did not exit cleanly"
