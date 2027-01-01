"""Disposable -I -S test worker only. Fixed SDK, no network transport."""
import os
import sys
from pathlib import Path


MOCK_ENDPOINT = "http://mock.invalid:11434/api/chat"
MOCK_BODY = (b'{"model":"fixture","stream":false,"messages":'
             b'[{"role":"user","content":"ping"}],"tools":[]}')


def _audit(event, args):
    if event.startswith("socket.") or event in ("subprocess.Popen", "os.system"):
        raise PermissionError("Offline fixture")


def _dependencies():
    # Trust the CI interpreter installation, never process .pth or user sites.
    exe = Path(sys.executable).absolute()
    if sys.platform == "win32":
        root = exe.parent.parent if exe.parent.name.lower() == "scripts" else exe.parent
        packages = root / "Lib" / "site-packages"
    else:
        root = exe.parent.parent
        packages = root / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    if not packages.is_dir() or packages.resolve() != root.resolve() / packages.relative_to(root):
        raise RuntimeError("Unavailable test dependencies")
    sys.path.append(str(packages))


def _check(request):
    if (request.method != "POST"
            or request.url != MOCK_ENDPOINT
            or request.headers.get_list("host") != ["mock.invalid:11434"]
            or "proxy-authorization" in request.headers
            or "authorization" in request.headers
            or request.content != MOCK_BODY):
        raise RuntimeError("Unexpected SDK request")


def _options(kwargs, respond):
    import httpx

    if any(k in kwargs for k in ("transport", "mounts", "proxy")):
        raise RuntimeError("Transport override")
    kwargs.update(transport=httpx.MockTransport(respond), trust_env=False, follow_redirects=False)
    return kwargs


def _complete(response):
    """Only the fixed, normally finished offline reply qualifies."""
    return (response.done is True and response.done_reason == "stop"
            and response.message.role == "assistant" and response.message.content == "offline")


def exercise(failure, *, hold=False, gated=False):
    if not sys.flags.isolated or not sys.flags.no_site or type(failure) is not bool:
        raise RuntimeError("Invalid fixture context")
    if any(key.upper().endswith("_PROXY") or key.upper().startswith(("OLLAMA_", "PYTHON"))
           for key in os.environ):
        raise RuntimeError("Unexpected environment")
    sys.addaudithook(_audit)
    _dependencies()
    import httpx

    attempts, clients = [], []
    authorized = not gated

    class Denied(Exception):
        pass

    def respond(request):
        attempts.append(request.url)
        if not authorized or len(attempts) != 1:
            raise RuntimeError("Unexpected dispatch")
        _check(request)
        if hold:
            from threading import Event

            # A single byte on this worker's private pipe, after validating the POST.
            sys.stdout.buffer.write(b"H")
            sys.stdout.buffer.flush()
            Event().wait(5)  # independent backstop, deliberately ignore cancellation
            raise TimeoutError("Fixture backstop")
        if failure:
            return httpx.Response(503, json={"error": "fixture unavailable"})
        return httpx.Response(200, json={
            "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": "offline"},
        })

    # Ollama also constructs a module-level client during import.
    def authorize(request):
        nonlocal authorized
        if authorized:
            raise Denied
        _check(request)
        sys.stdout.buffer.write(b"?")
        sys.stdout.buffer.flush()
        stream = sys.stdin.buffer.raw
        if stream.read(1) != b"Y" or stream.read(1) != b"":
            raise Denied
        authorized = True

    class Local(httpx.Client):
        def __init__(self, **kwargs):
            super().__init__(**_options(kwargs, respond))
            if gated:
                self.event_hooks["request"].append(authorize)
            clients.append(self)

    class LocalAsync(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(**_options(kwargs, respond))

    httpx.Client, httpx.AsyncClient = Local, LocalAsync
    try:
        import ollama

        with ollama.Client(host="http://mock.invalid:11434", timeout=1) as client:
            try:
                response = client.chat(model="fixture", messages=[{"role": "user", "content": "ping"}])
            except Denied:
                if attempts:
                    raise RuntimeError("Unexpected dispatch")
                return False
            except ollama.ResponseError as error:
                valid = failure and error.status_code == 503
            else:
                valid = not failure and _complete(response)
    finally:
        for session in clients:
            if not session.is_closed:
                session.close()
    if not valid or len(attempts) != 1:
        raise RuntimeError("Unverified SDK response")
