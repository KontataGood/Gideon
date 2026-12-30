"""Test-only PreviewStore for a dedicated SQLite connection owned by the fixture."""

import sqlite3

from gideon.core.rule_preview import decode_preview_set


class SQLiteSlot:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def initialize(self, raw: bytes):
        decode_preview_set(raw)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("""
                CREATE TABLE preview (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    revision INTEGER NOT NULL CHECK (typeof(revision) = 'integer' AND revision >= 0),
                    payload BLOB NOT NULL CHECK (typeof(payload) = 'blob' AND length(payload) <= 8192)
                )
            """)
            self.db.execute("INSERT INTO preview VALUES (1, 0, ?)", (raw,))

    def read(self) -> tuple[int, bytes]:
        row = self.db.execute("SELECT revision, payload FROM preview WHERE slot = 1").fetchone()
        if row is None:
            raise FileNotFoundError("Missing preview slot")
        return row

    def compare_exchange(self, expected, replacement) -> bool:
        old, before = expected
        new, after = replacement
        if (type(old) is not int or type(new) is not int
                or not 0 <= old < 2**63 - 1 or new != old + 1):
            raise ValueError("Invalid revision transition")
        decode_preview_set(before)
        decode_preview_set(after)
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                changed = self.db.execute(
                    "UPDATE preview SET revision = ?, payload = ? "
                    "WHERE slot = 1 AND revision = ? AND payload = ?",
                    (new, after, old, before),
                ).rowcount
        except sqlite3.Error:
            raise OSError("SQLite preview write unconfirmed") from None
        return changed == 1


def held_writer(path, replacement, channel):
    """Spawn target. Pause after the slot UPDATE, before SQLite commits it."""
    import os
    from contextlib import closing

    class HeldConnection(sqlite3.Connection):
        def __exit__(self, kind, value, traceback):
            if kind is None:
                assert self.in_transaction
                assert SQLiteSlot(self).read() == (1, replacement)
                channel.send_bytes(b"held")
                if not channel.poll(10):
                    raise TimeoutError("No transaction decision")
                decision = channel.recv_bytes(8)
                if decision == b"exit":
                    os._exit(23)  # Only this test child. No commit or Python cleanup.
                if decision != b"commit":
                    raise ValueError("Unknown transaction decision")
            return super().__exit__(kind, value, traceback)

    with channel, closing(sqlite3.connect(path, timeout=0, factory=HeldConnection)) as db:
        slot = SQLiteSlot(db)
        if not slot.compare_exchange(slot.read(), (1, replacement)):
            raise RuntimeError("Unexpected conflict")
        channel.send_bytes(b"committed")
