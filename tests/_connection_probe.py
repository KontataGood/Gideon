"""Test only. Separate loopback client, private control pipe, optional fixed synthetic GET."""
import os
import select
from secrets import token_bytes
import socket
import struct
import sys
from time import monotonic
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


# Only operation in v1: list synthetic tags. Network order, server first.
_BINDING = struct.Struct("!BB16s16s4sH4sH")


def _binding(request, nonce, pair):
    (server, port), (client, local_port) = pair
    return _BINDING.pack(1, 1, request, nonce, socket.inet_aton(server), port,
                         socket.inet_aton(client), local_port)


def _read_binding(control):
    if not control.poll(5):
        raise TimeoutError
    return control.recv_bytes(_BINDING.size + 1)


def _client(port, control, request):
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

        deadline = monotonic() + 60  # One test budget, including setup.
        original = connect()
        observed = announce(original)
        attempt = _attempt(original, observed)
        command = _byte(control)
        if request is not None:
            if command not in (b"g", b"j"):
                raise ValueError("Missing binding request")
            binding = _binding(request, token_bytes(16), observed)
            control.send_bytes(b"?" + binding)
            grant = _read_binding(control)
            decision = b"y" if grant == b"+" + binding else b"n"
            _sdk_get(port, original, attempt, decision, control, deadline,
                     binding=binding, barriers=command == b"j")
            return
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
        decision = _byte(control)
        owner_ok = decision == b"y"
        if http:
            _sdk_get(port, current, attempt, decision, control, deadline)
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
def _session(*, watchdog=False, request=None):
    ctx = get_context("spawn")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((_LOCAL, 0))
        listener.listen(1)
        listener.settimeout(8)
        parent, remote = ctx.Pipe()
        with parent, remote:
            child = ctx.Process(target=_client, args=(listener.getsockname()[1], remote, request))
            child.start()
            try:
                remote.close()
                conn, _ = listener.accept()
                with conn:
                    expected = _endpoint(parent), _endpoint(parent)
                    yield conn, expected, listener, parent, child
                if watchdog:
                    assert child.exitcode is not None
                    return  # Watchdog fixture already reaped the client.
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
    with _session() as (conn, expected, _, _, _):
        yield conn, expected


def observe_dispatch(command, *, response=None):
    """Interpose a deterministic barrier after the original owner check."""
    with _session() as (conn, expected, listener, parent, _), ExitStack() as stack:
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
        decision = b"n" if command == b"n" else b"y"
        if response in _PARTIAL:
            decision = b"v"
        parent.send_bytes(b"e" if response == "expired" else decision)
        if response is not None:
            return _exchange(current, listener, parent, command, response)
        calls, = _byte(parent)
        if not consistent(current, pair, check):
            raise RuntimeError("Unexpected TCP payload or disconnect")
        return expected[0] == pair[0], expected == pair, calls


def _wire(port):
    return (f"GET /api/tags HTTP/1.1\r\nHost: {_LOCAL}:{port}\r\n"
            "Connection: close\r\n\r\n").encode("ascii")


_PARTIAL = ("slow", "cancel_wait", "partial_loss", "split")
_BODY = b'{"models":[]}'
_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 13\r\n\r\n" + _BODY
_REDIRECT = b"HTTP/1.1 307 Redirect\r\nLocation: /other\r\nContent-Length: 0\r\n\r\n"


def _sdk_get(port, current, attempt, decision, control, deadline, *, binding=None, barriers=False):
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

    import httpx
    import ollama

    pair = current.getpeername(), current.getsockname()
    host = f"http://{_LOCAL}:{port}"
    calls = []

    class Denied(Exception):
        pass

    class Cancelled(Exception):
        pass

    # Private barrier messages advance the clock, never the deadline.
    elapsed = 60 if decision == b"e" else 0

    def remaining():
        nonlocal elapsed
        if control.poll():
            signal = _byte(control)
            if signal == b"c":
                raise Cancelled
            assert signal == b"t"
            elapsed += 30
        left = deadline - (monotonic() + elapsed)
        if left <= 0:
            raise TimeoutError
        return left

    written = []

    class Pinned(httpx.BaseTransport):
        def handle_request(self, request):
            calls.append(1)
            if (len(calls) != 1 or request.method != "GET"
                    or request.url != httpx.URL(host + "/api/tags") or request.content):
                raise AssertionError("Unexpected SDK request")

            def write(sock):
                if decision in (b"b", b"w"):
                    control.send_bytes(b"a")
                    assert _byte(control) == b"g"
                    sock.setblocking(True)
                    if decision == b"w":
                        sock.sendall(_wire(port))
                    # Deliberately uncooperative. Only the parent owns the deadline.
                    for marker, expected in zip(b"pqr", b"HTT"):
                        control.send_bytes(bytes([marker]))
                        assert sock.recv(1) == bytes([expected])
                    raise AssertionError("Unexpected extra data")
                cut = None
                if binding is not None:
                    control.send_bytes(b"!" + binding)
                    if _read_binding(control) != b">" + binding:
                        raise Denied
                    if barriers:
                        control.send_bytes(b"a")  # Final grant received.
                        cut = _byte(control)
                        if cut == b"c":
                            raise Cancelled
                        if cut not in (b"d", b"p", b"l"):
                            raise Denied
                with ExitStack() as resources:
                    if cut == b"d":
                        sock = resources.enter_context(sock.dup())
                        assert (sock.getpeername(), sock.getsockname()) == pair
                    if sock is not current or (sock.getpeername(), sock.getsockname()) != pair:
                        raise Denied
                    sock.settimeout(min(5, remaining()))
                    if cut == b"l":
                        # Pause after the last poll. Leave cancellation queued.
                        control.send_bytes(b"w")
                        assert control.poll(5)
                    written.append(True)  # Even a partial write is uncertain.
                    wire = _wire(port)
                    if cut == b"p":
                        sock.sendall(wire[:1])
                        control.send_bytes(b"w")
                        assert control.poll(5)
                        remaining()  # Cancellation stops the unsent suffix.
                        wire = wire[1:]
                    sock.sendall(wire)

            attempt(current, decision in (b"y", b"e", b"v", b"b", b"w"), write)
            if not written:
                raise Denied
            # Exact fixture frames only. No unbounded buffered HTTP reads.
            data = b""
            while True:
                if not select.select([current], [], [], min(.05, remaining()))[0]:
                    continue
                current.settimeout(min(5, remaining()))
                chunk = current.recv(128 - len(data))
                if not chunk:
                    raise EOFError
                data += chunk
                remaining()
                if data == _OK:
                    return httpx.Response(200, content=_BODY)
                if data == _REDIRECT:
                    return httpx.Response(307, headers={"Location": "/other"})
                assert _OK.startswith(data) or _REDIRECT.startswith(data)
                if decision == b"v" and len(data) in (len(_OK) - 2, len(_OK) - 1):
                    control.send_bytes(b"p")  # Partial body consumed.

    client = ollama.Client(host=host, transport=Pinned(), trust_env=False,
                           follow_redirects=False, timeout=5)
    try:
        assert client.list().models == []
        result = b"o"
    except Denied:
        result = b"n"
    except TimeoutError:
        result = b"t" if written else b"e"
    except Cancelled:
        result = b"c" if written else b"n"
    except (EOFError, ConnectionError):
        result = b"u"
    except ollama.ResponseError as error:
        assert error.status_code == 307
        result = b"r"
    assert len(calls) == 1 and not blocked
    if barriers:
        replay = []
        attempt(current, True, replay.append)
        assert not replay
    current.shutdown(socket.SHUT_WR)
    control.send_bytes(result)
    _byte(control)


def _expect_get(conn, listener):
    remaining = _wire(listener.getsockname()[1])
    while remaining:
        part = conn.recv(len(remaining))
        assert part and remaining.startswith(part)
        remaining = remaining[len(part):]


def _exchange(conn, listener, control, command, response):
    conn.settimeout(10)
    if command == b"s" and response != "expired":
        _expect_get(conn, listener)
        if response == "revoke_after":
            # The whole GET has arrived. There is no response to confirm execution.
            control.send_bytes(b"c")
        elif response in _PARTIAL:
            conn.sendall(_OK[:-2])
            assert _byte(control) == b"p"
            if response == "cancel_wait":
                control.send_bytes(b"c")
            elif response == "partial_loss":
                conn.shutdown(socket.SHUT_WR)
            else:
                control.send_bytes(b"t")
                conn.sendall(_OK[-2:-1])
                assert _byte(control) == b"p"
                if response == "slow":
                    control.send_bytes(b"t")
                else:
                    conn.sendall(_OK[-1:])
        else:
            if response == "ok":
                conn.sendall(_OK)
            elif response == "redirect":
                conn.sendall(_REDIRECT)
            else:
                assert response == "lost"
            conn.shutdown(socket.SHUT_WR)
    return _finish_exchange(conn, listener, control)


def _finish_exchange(conn, listener, control):
    result = _byte(control)
    conn.settimeout(5)
    assert conn.recv(1) == b""  # No extra bytes after the expected prefix.
    assert not select.select([listener], [], [], 0)[0]
    return result



def observe_watchdog(mode):
    """Real parent clock, SDK and pinned socket ready before timed admission."""
    from subprocess import TimeoutExpired
    from types import SimpleNamespace

    from gideon.ai.isolation import _finish

    with _session(watchdog=True) as (conn, pair, listener, control, child), owner_check(conn) as check:
        assert consistent(conn, pair, check)
        control.send_bytes(b"h")
        control.send_bytes(b"s")
        assert (_endpoint(control), _endpoint(control)) == pair
        assert consistent(conn, pair, check)
        control.send_bytes(b"b" if mode == "before" else b"w")
        assert _byte(control) == b"a"
        assert consistent(conn, pair, check)
        start = monotonic()
        deadline = start + 1.0
        control.send_bytes(b"g")

        def marker(value):
            assert control.poll(max(0, deadline - monotonic()))
            assert control.recv_bytes(1) == value

        marker(b"p")
        if mode != "before":
            wire = _wire(listener.getsockname()[1])
            while wire:
                conn.settimeout(max(0, deadline - monotonic()))
                part = conn.recv(len(wire))
                assert part and wire.startswith(part)
                wire = wire[len(part):]
        if mode == "slow":
            for offset, data, ack in ((.2, b"H", b"q"), (.4, b"T", b"r")):
                assert not control.poll(max(0, start + offset - monotonic()))
                conn.sendall(data)
                marker(ack)
        if mode != "cancel":
            while monotonic() < deadline:
                assert not control.poll(max(0, deadline - monotonic()))

        def wait(timeout):
            child.join(timeout)
            if child.exitcode is None:
                raise TimeoutExpired("fixture", timeout)

        assert child.is_alive()
        stop = monotonic()
        stage = _finish(SimpleNamespace(
            poll=lambda: child.exitcode, wait=wait,
            terminate=child.terminate, kill=child.kill,
        ))
        elapsed = monotonic() - stop
        assert stage in ("terminate", "kill") and child.exitcode is not None
        conn.settimeout(3)
        try:
            assert conn.recv(1) == b""
        except ConnectionResetError:
            pass  # Abrupt process exit can reset TCP.
        assert not select.select([listener], [], [], 0)[0]
        return stop - start, elapsed, stage



def observe_bound_get(fault, *, check_ns=100, revoke=False, revoke_after=False, cut=None):
    """Single-use grant on the private pipe, with optional post-check corruption."""
    request = token_bytes(16)
    with _session(request=request) as (conn, pair, listener, control, _), owner_check(conn) as check:
        control.send_bytes(b"g" if cut is None else b"j")
        offer = _read_binding(control)
        if len(offer) != _BINDING.size + 1:
            raise ValueError("Wrong offer size")
        nonce = _BINDING.unpack(offer[1:])[3]
        binding = _binding(request, nonce, (conn.getsockname(), conn.getpeername()))
        if offer != b"?" + binding or not consistent(conn, pair, check):
            raise ValueError("Unverified offer")
        grant = bytearray(b"+" + binding)
        if fault == "short":
            grant.pop()
        elif fault:
            # Prefix, version, operation, request, instance, server and client.
            offset = {"operation": 2, "request": 3, "instance": 19, "peer": -1}[fault]
            grant[offset] ^= 1
        # Host-only fixture ticks. A proposal is not permission to send.
        issued_ns, ttl_ns = 100, 10
        control.send_bytes(bytes(grant))
        if fault:
            return _exchange(conn, listener, control, b"n", "ok")
        if _read_binding(control) != b"!" + binding:
            raise ValueError("Unexpected commit request")
        # Single host decision, no second commit on this private pipe.
        approved = (not revoke and type(check_ns) is int
                    and issued_ns <= check_ns < issued_ns + ttl_ns
                    and consistent(conn, pair, check))
        control.send_bytes((b">" if approved else b"-") + binding)
        if cut is not None:
            assert approved and _byte(control) == b"a"
            assert consistent(conn, pair, check)
            control.send_bytes(cut)
            if cut in (b"l", b"p"):
                assert _byte(control) == b"w"
                conn.settimeout(5)
                if cut == b"p":
                    assert conn.recv(1) == b"G"
                else:
                    assert consistent(conn, pair, check)  # No byte yet.
                control.send_bytes(b"c")
                if cut == b"l":
                    conn.settimeout(5)
                    _expect_get(conn, listener)
            return _finish_exchange(conn, listener, control)
        response = "revoke_after" if revoke_after else "ok"
        return _exchange(conn, listener, control, b"s" if approved else b"n", response)
