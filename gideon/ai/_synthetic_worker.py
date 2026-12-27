"""Fixed offline fixture. One bounded ASCII request, one response, then exit."""

import re
import sys
from threading import Thread


def main():
    stream = sys.stdin.buffer.raw  # no buffered lock held at interpreter shutdown
    frame = stream.readline(65)
    match = re.fullmatch(rb"v1 (echo|stall) ([0-9a-f]{32})\n", frame)
    if not match:
        return 2
    mode, uid = match.groups()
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
    sys.stdout.buffer.write(b"v1 ok " + uid + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
