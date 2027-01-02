"""Fixed offline fixture. One bounded request, one response, then exit."""

import re
import sys
from threading import Thread


FRAME_LIMIT = 64
TEXT_LIMIT = 256
ERROR_SAMPLE = "fixture-error"
SAMPLES = ("Hello, мир 🌍\n", "Я" * 128)


def failure_frame(uid, call):
    return b"v3 fail " + uid + b" " + call + b" 0\n"


def _allowed(kind, text):
    return text in SAMPLES or (kind == b"text" and text == ERROR_SAMPLE)


def text_frame(kind, uid, call, text):
    if (kind not in (b"text", b"done") or type(text) is not str
            or len(text) > TEXT_LIMIT or not _allowed(kind, text)
            or not re.fullmatch(rb"[0-9a-f]{32}", uid)
            or not re.fullmatch(rb"[0-9a-f]{16}", call)):
        raise ValueError("Invalid synthetic frame.")
    body = text.encode("utf-8")
    if len(body) > TEXT_LIMIT:
        raise ValueError("Invalid synthetic size.")
    return b" ".join((b"v3", kind, uid, call, str(len(body)).encode("ascii"))) + b"\n" + body


def read_text(header, stream, kind, *, gated=False):
    if type(header) is not bytes or len(header) > FRAME_LIMIT:
        return None
    match = re.fullmatch(
        rb"v3 (text|done) ([0-9a-f]{32}) ([0-9a-f]{16}) ([1-9][0-9]{0,2})\n", header)
    if not match or match[1] != kind:
        return None
    size = int(match[4])
    if size > TEXT_LIMIT:
        return None
    body = stream.read(size)
    if len(body) != size or stream.read(1) != (b"\n" if gated else b""):
        return None
    try:
        text = body.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    return (match[2], match[3], text) if _allowed(kind, text) else None


def parse_request(frame):
    if type(frame) is not bytes or len(frame) > FRAME_LIMIT:
        return None
    match = re.fullmatch(rb"v2 (echo|stall) ([0-9a-f]{32}) ([0-9a-f]{16})\n", frame)
    return match.groups() if match else None


# v4 is a closed two-command protocol. No socket, SDK or tool invocation.
MARKER_PLANS = {
    1: b'{"version":1,"steps":[{"tool":"fixture_marker","arguments":{"step":"mark"}}]}',
    2: b'{"version":1,"steps":[{"tool":"fixture_marker","arguments":{"step":"flag"}}]}',
}


def _marker_worker(header, stream, writer):
    match = re.fullmatch(rb"v4 (demo note|demo star) ([0-9a-f]{32}) ([0-9a-f]{16})\n", header)
    if not match:
        return 2
    command, uid, call = match.groups()
    op = 1 if command == b"demo note" else 2
    binding = b"4" + bytes([op]) + bytes.fromhex((uid + call).decode("ascii"))
    for offer, expected in ((b"?", b"+"), (b"!", b">")):
        writer.write(offer + binding)
        writer.flush()
        if stream.read(1 + len(binding)) != expected + binding:
            return 2
    if stream.read(1):
        return 2
    writer.write(b"=" + binding + MARKER_PLANS[op])
    return 0


def main():
    stream = sys.stdin.buffer.raw  # no buffered lock held at interpreter shutdown
    header = stream.readline(FRAME_LIMIT + 1)
    if header.startswith(b"v4 ") and not sys.argv[1:]:
        return _marker_worker(header, stream, sys.stdout.buffer)
    gated = header == b"gate-v1\n" and sys.argv[1:] == ["--offline-sdk"]
    if gated:
        header = stream.readline(FRAME_LIMIT + 1)
        if not header.startswith(b"v3 "):
            return 2
    if header.startswith(b"v3 "):
        data = read_text(header, stream, b"text", gated=gated)
        if data is None:
            return 2
        if sys.argv[1:] == ["--offline-sdk"]:
            import runpy
            from pathlib import Path

            try:
                fixture = runpy.run_path(str(Path(__file__).with_name("_offline_ollama.py")))
                if gated and data[2] != SAMPLES[0]:
                    return 2
                if fixture["exercise"](data[2] == ERROR_SAMPLE, hold=data[2] == SAMPLES[1],
                                       gated=gated) is False:
                    return 3  # denied before any mock transport attempt
            except Exception:
                return 2
            if data[2] != ERROR_SAMPLE:
                data = (data[0], data[1], SAMPLES[1])
        reply = (failure_frame(data[0], data[1]) if data[2] == ERROR_SAMPLE
                 else text_frame(b"done", *data))
        sys.stdout.buffer.write(reply)
        return 0
    request = parse_request(header)
    if request is None:
        return 2
    mode, uid, invocation = request
    if mode == b"stall":
        trailing = []
        reader = Thread(target=lambda: trailing.append(stream.read(1)), daemon=True)
        reader.start()
        if sys.argv[1:] == ["--job-probe"]:
            sys.stdout.buffer.write(b"R")
            sys.stdout.buffer.flush()
        reader.join(4)  # backstop if another writer keeps the pipe open
        if reader.is_alive():
            return 4
        return 3 if trailing == [b""] else 2
    if stream.read(1) != b"":
        return 2
    sys.stdout.buffer.write(b"v2 ok echo " + uid + b" " + invocation + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
