"""Test only. Separate loopback client, private control pipe, no TCP payload."""
import os
import socket
import struct
import sys
from contextlib import ExitStack, contextmanager
from multiprocessing import get_context

_LOCAL = "127.0.0.1"


def _attempt(original, observed):
    # Sequential test client. Consume even a denied attempt before invoking the spy.
    used = False

    def once(current, owner_ok, spy):
        nonlocal used
        if used:
            return
        used = True
        if current is original and owner_ok is True:
            pair = current.getpeername(), current.getsockname()
            if pair == observed:
                spy(current)

    return once


def _byte(control):
    if not control.poll(12):
        raise TimeoutError
    return control.recv_bytes(1)


def _client(port, control):
    with control, ExitStack() as stack:
        def connect():
            client = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            client.settimeout(5)
            client.connect((_LOCAL, port))
            return client

        def announce(client):
            pair = client.getpeername(), client.getsockname()
            for address, number in pair:
                control.send_bytes(struct.pack("!4sH", socket.inet_aton(address), number))
            return pair

        original = connect()
        attempt = _attempt(original, announce(original))
        command = _byte(control)
        if command == b"x":
            return
        if command == b"r":
            original.close()
            current = connect()
        elif command == b"d":
            current = stack.enter_context(original.dup())
        elif command in (b"s", b"n"):
            current = original
        else:
            raise ValueError
        announce(current)
        owner_ok = _byte(control) == b"y"
        calls = []
        attempt(current, owner_ok, calls.append)
        attempt(original, True, calls.append)  # Cannot revive a consumed selection.
        control.send_bytes(bytes([len(calls)]))
        _byte(control)


def _endpoint(control):
    if not control.poll(5):
        raise TimeoutError
    address, number = struct.unpack("!4sH", control.recv_bytes(6))
    return socket.inet_ntoa(address), number


@contextmanager
def _session():
    ctx = get_context("spawn")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((_LOCAL, 0))
        listener.listen(1)
        listener.settimeout(8)
        parent, remote = ctx.Pipe()
        with parent, remote:
            child = ctx.Process(target=_client, args=(listener.getsockname()[1], remote))
            child.start()
            try:
                remote.close()
                conn, _ = listener.accept()
                with conn:
                    expected = _endpoint(parent), _endpoint(parent)
                    yield conn, expected, listener, parent
                parent.send_bytes(b"x")
                child.join(5)
                if child.exitcode != 0:
                    raise RuntimeError("Client did not exit cleanly")
            finally:
                if child.is_alive():
                    child.kill()
                child.join(5)
                child.close()


def _windows_owner(pair):
    import ctypes as c

    # AF_INET, TCP_TABLE_OWNER_PID_CONNECTIONS. Match the accepted row only.
    read = c.WinDLL("iphlpapi.dll", winmode=0x800).GetExtendedTcpTable
    read.argtypes = [c.c_void_p, c.POINTER(c.c_uint32), c.c_int, c.c_uint32, c.c_int, c.c_uint32]
    read.restype = c.c_uint32
    size = c.c_uint32(1024 * 1024)
    buf = c.create_string_buffer(size.value)
    if read(buf, c.byref(size), 0, 2, 4, 0) or not 4 <= size.value <= len(buf):
        raise OSError
    raw = buf.raw
    end = 4 + 24 * struct.unpack_from("<I", raw)[0]
    if end > size.value:
        raise ValueError
    owners = []
    for start in range(4, end, 24):
        if struct.unpack_from("<I", raw, start)[0] != 5:  # ESTABLISHED
            continue
        endpoints = tuple((socket.inet_ntoa(raw[i:i+4]), struct.unpack_from(">H", raw, i+4)[0])
                          for i in (start + 4, start + 12))
        if endpoints == pair:
            owners.append(struct.unpack_from("<I", raw, start + 20)[0])
    return len(owners) == 1 and owners[0] == os.getpid()


@contextmanager
def owner_check(conn):
    if sys.platform == "win32":
        from tests.ollama_report import _owner

        with _owner(os.getpid()) as stamp:
            first = stamp()
            yield lambda pair: _windows_owner(pair) and stamp() == first
    else:
        # Cooperative proof only: the server itself holds the accepted descriptor.
        owner = os.getpid()
        inode = os.fstat(conn.fileno()).st_ino
        yield lambda pair: (owner == os.getpid() and inode > 0
                            and os.fstat(conn.fileno()).st_ino == inode)


def consistent(conn, expected, check):
    """Two observations only. No authorization or dispatch follows."""
    try:
        for _ in range(2):
            pair = conn.getsockname(), conn.getpeername()
            if pair != expected or any(host != _LOCAL for host, _ in pair):
                return False
            if check(pair) is not True:
                return False
            conn.setblocking(False)
            try:
                conn.recv(1, socket.MSG_PEEK)
            except BlockingIOError:
                continue
            return False  # EOF or unexpected payload
        return True
    except (OSError, ValueError, struct.error):
        return False


@contextmanager
def owned_pair():
    with _session() as (conn, expected, _, _):
        yield conn, expected


def observe_dispatch(command):
    """Interpose a deterministic barrier after the original owner check."""
    with _session() as (conn, expected, listener, parent), ExitStack() as stack:
        first = stack.enter_context(owner_check(conn))
        if not consistent(conn, expected, first):
            raise RuntimeError("Initial observation failed")
        parent.send_bytes(command)
        current = conn
        if command == b"r":
            replacement, _ = listener.accept()
            current = stack.enter_context(replacement)
        pair = _endpoint(parent), _endpoint(parent)
        check = stack.enter_context(owner_check(current))
        # Even a valid new connection to the same owner cannot inherit the grant.
        if not consistent(current, pair, check):
            raise RuntimeError("Second observation failed")
        parent.send_bytes(b"n" if command == b"n" else b"y")
        calls, = _byte(parent)
        if not consistent(current, pair, check):
            raise RuntimeError("Unexpected TCP payload or disconnect")
        return expected[0] == pair[0], expected == pair, calls
