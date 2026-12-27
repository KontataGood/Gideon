"""Fixed offline fixture. One bounded ASCII request, one response, then exit."""

import re
import sys
from threading import Thread


FRAME_LIMIT = 64


def parse_request(frame):
    if type(frame) is not bytes or len(frame) > FRAME_LIMIT:
        return None
    match = re.fullmatch(rb"v2 (echo|stall) ([0-9a-f]{32}) ([0-9a-f]{16})\n", frame)
    return match.groups() if match else None


def main():
    stream = sys.stdin.buffer.raw  # no buffered lock held at interpreter shutdown
    request = parse_request(stream.readline(FRAME_LIMIT + 1))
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
