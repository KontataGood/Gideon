"""Fixed offline fixture. One bounded ASCII request, one response, then exit."""

import re
import sys
import time


def main():
    frame = sys.stdin.buffer.read(65)
    match = re.fullmatch(rb"v1 (echo|stall) ([0-9a-f]{32})\n", frame)
    if not match:
        return 2
    mode, uid = match.groups()
    if mode == b"stall":
        time.sleep(4)  # finite backstop even if the test parent disappears
    sys.stdout.buffer.write(b"v1 ok " + uid + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
