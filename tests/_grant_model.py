"""Executable proposal only. Two sequential peers, no I/O or provider."""

from struct import Struct

# Marker, proposal version, operation, request, call, nonce, server and client.
FRAME = Struct("!cBB16s8s16s4sH4sH")
LOCAL = bytes((127, 0, 0, 1))


def frame(marker, *, call=b"C" * 8):
    return FRAME.pack(marker, 2, 1, b"R" * 16, call, b"N" * 16, LOCAL, 40001, LOCAL, 40002)


class Peer:
    """One prevalidated synthetic binding. Consume each transition before output."""

    def __init__(self, *, host):
        self.steps = [(b"?", b"+"), (b"!", b">"), (b"=", None)] if host else [
            (b"+", b"!"), (b">", b"=")]
        self.grants = self.writes = 0
        self.confirmed = False

    def close(self):
        self.steps.clear()

    def receive(self, message, *, allowed=None, clean_exit=False):
        if not self.steps:
            return None
        expected, reply = self.steps.pop(0)
        if (type(message) is not bytes or message != frame(expected)
                or (reply == b">" and allowed is not True)):
            self.close()
            return None
        if reply == b">":
            self.grants += 1  # Even if the final frame never reaches the worker.
        if expected == b">":
            self.writes += 1  # Fixed synthetic send spy and successful mock response.
        if expected == b"=":
            self.confirmed = clean_exit is True
        return frame(reply) if reply is not None else None

    def outcome(self):
        if self.confirmed:
            return "CONFIRMED"
        return "UNKNOWN" if self.grants else "DENIED"
