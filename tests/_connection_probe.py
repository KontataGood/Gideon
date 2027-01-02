"""Test only. Separate loopback client, private control pipe, optional fixed synthetic GET."""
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
        http = command == b"h"
        if http:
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
        if http:
            _sdk_get(port, current, attempt, owner_ok, control)
            return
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


def observe_dispatch(command, *, response=None):
    """Interpose a deterministic barrier after the original owner check."""
    with _session() as (conn, expected, listener, parent), ExitStack() as stack:
        first = stack.enter_context(owner_check(conn))
        if not consistent(conn, expected, first):
            raise RuntimeError("Initial observation failed")
        if response is not None:
            parent.send_bytes(b"h")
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
        if response is not None:
            return _exchange(current, listener, parent, command, response)
        calls, = _byte(parent)
        if not consistent(current, pair, check):
            raise RuntimeError("Unexpected TCP payload or disconnect")
        return expected[0] == pair[0], expected == pair, calls


def _wire(port):
    return (f"GET /api/tags HTTP/1.1\r\nHost: {_LOCAL}:{port}\r\n"
            "Connection: close\r\n\r\n").encode("ascii")


def _sdk_get(port, current, attempt, approved, control):
    # Spawned test client only. All deliberate connections already exist.
    blocked = []

    def guard(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            blocked.append(event)
            raise PermissionError

    sys.addaudithook(guard)
    for key in list(os.environ):
        if key.upper().startswith("OLLAMA_") or key.upper().endswith("_PROXY"):
            del os.environ[key]

    import http.client
    import httpx
    import ollama

    host = f"http://{_LOCAL}:{port}"
    calls = []

    class Denied(Exception):
        pass

    class Pinned(httpx.BaseTransport):
        def handle_request(self, request):
            calls.append(1)
            if (len(calls) != 1 or request.method != "GET"
                    or request.url != httpx.URL(host + "/api/tags") or request.content):
                raise AssertionError("Unexpected SDK request")
            sent = []

            def write(sock):
                sock.sendall(_wire(port))
                sent.append(True)

            attempt(current, approved, write)
            if not sent:
                raise Denied
            with http.client.HTTPResponse(current) as reply:
                reply.begin()
                data = reply.read(65)
                if len(data) > 64:
                    raise ValueError
                return httpx.Response(reply.status, headers=reply.getheaders(), content=data)

    client = ollama.Client(host=host, transport=Pinned(), trust_env=False,
                           follow_redirects=False, timeout=5)
    try:
        assert client.list().models == []
        result = b"o"
    except Denied:
        result = b"n"
    except http.client.RemoteDisconnected:
        result = b"u"
    except ollama.ResponseError as error:
        assert error.status_code == 307
        result = b"r"
    assert len(calls) == 1 and not blocked
    current.shutdown(socket.SHUT_WR)
    control.send_bytes(result)
    _byte(control)


def _exchange(conn, listener, control, command, response):
    import select

    conn.settimeout(10)
    if command == b"s":
        remaining = _wire(listener.getsockname()[1])
        while remaining:
            part = conn.recv(len(remaining))
            assert part and remaining.startswith(part)
            remaining = remaining[len(part):]
        if response == "ok":
            conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 13\r\n\r\n{"models":[]}')
        elif response == "redirect":
            conn.sendall(b"HTTP/1.1 307 Redirect\r\nLocation: /other\r\nContent-Length: 0\r\n\r\n")
        else:
            assert response == "lost"
        conn.shutdown(socket.SHUT_WR)
    result = _byte(control)
    assert conn.recv(1) == b""  # EOF after exactly one GET or zero bytes
    assert not select.select([listener], [], [], 0)[0]
    return result
