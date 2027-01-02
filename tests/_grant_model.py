"""Executable proposal only. Two sequential peers, no I/O or provider."""

from struct import Struct

# Marker, proposal version, operation, request, call, nonce, server and client.
FRAME = Struct("!cBB16s8s16s4sH4sH")
LOCAL = bytes((127, 0, 0, 1))


def frame(marker, *, request=b"R" * 16, call=b"C" * 8, operation=1):
    return FRAME.pack(marker, 2, operation, request, call, b"N" * 16, LOCAL, 40001, LOCAL, 40002)


# Only the native pipe fixture appends this fixed-width mock response.
PLAN = b'{"version":1,"steps":[{"tool":"fixture_marker","arguments":{"step":"mark"}}]}'
PLANS = {1: PLAN, 2: PLAN.replace(b'"mark"', b'"flag"')}


class Peer:
    """One prevalidated synthetic binding. Consume each transition before output."""

    def __init__(self, *, host, request=b"R" * 16, call=b"C" * 8, operation=1):
        if type(operation) is not int or operation not in PLANS:
            raise ValueError("Unknown mock operation")
        self.operation = operation
        self.identity = request + call
        self.record = lambda marker: frame(marker, request=request, call=call, operation=operation)
        self.steps = [(b"?", b"+"), (b"!", b">"), (b"=", None)] if host else [
            (b"+", b"!"), (b">", b"=")]
        self.grants = self.writes = 0
        self.confirmed = False
        self.confirmed_plan = None

    def close(self):
        self.steps.clear()

    def receive(self, message, *, allowed=None, clean_exit=False):
        if not self.steps:
            return None
        expected, reply = self.steps.pop(0)
        if (type(message) is not bytes or message != self.record(expected)
                or (reply == b">" and allowed is not True)):
            self.close()
            return None
        if reply == b">":
            self.grants += 1  # Even if the final frame never reaches the worker.
        if expected == b">":
            self.writes += 1  # Fixed synthetic send spy and successful mock response.
        if expected == b"=":
            self.confirmed = clean_exit is True
        return self.record(reply) if reply is not None else None

    def outcome(self):
        if self.confirmed:
            return "CONFIRMED"
        return "UNKNOWN" if self.grants else "DENIED"



def _pipe_worker():
    """Fixed test sibling of the copied native guard. No provider or imports from IPC."""
    import sys

    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    identity = reader.read(24)
    # This fixed mock sees only the synthetic utterance, never a host operation ID.
    command = reader.read(9)
    choice = {b"demo note": 1, b"demo star": 2}.get(command)
    if len(identity) != 24 or choice is None:
        return 2
    peer = Peer(host=False, request=identity[:16], call=identity[16:], operation=choice)
    writer.write(peer.record(b"?"))
    writer.flush()
    for _ in range(2):
        data = reader.read(FRAME.size)
        if not data:
            return 0 if not peer.writes else 2
        reply = peer.receive(data)
        if reply is None:
            return 2
        writer.write(reply + PLANS[peer.operation] if peer.writes else reply)
        writer.flush()
    return 0 if peer.writes == 1 and not reader.read(1) else 2


if __name__ == "__main__":
    raise SystemExit(_pipe_worker())
