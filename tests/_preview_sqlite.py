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
            if self.db.execute("PRAGMA main.user_version").fetchone() != (0,):
                raise ValueError("Already versioned")
            self.db.execute("""
                CREATE TABLE main.preview (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    revision INTEGER NOT NULL CHECK (typeof(revision) = 'integer' AND revision >= 0),
                    payload BLOB NOT NULL CHECK (typeof(payload) = 'blob' AND length(payload) <= 8192)
                )
            """)
            self.db.execute("INSERT INTO main.preview VALUES (1, 0, ?)", (raw,))
            self.db.execute("PRAGMA main.user_version = 1")

    def read(self) -> tuple[int, bytes]:
        if self.db.in_transaction:
            return self._read_current()
        self.db.execute("BEGIN")
        try:
            return self._read_current()
        finally:
            self.db.rollback()

    def _read_current(self) -> tuple[int, bytes]:
        if self.db.execute("PRAGMA main.user_version").fetchone() != (1,):
            raise ValueError("Unsupported preview schema")
        if self.db.execute(
            "SELECT type FROM main.sqlite_schema WHERE name = 'preview'"
        ).fetchone() != ("table",):
            raise ValueError("Missing preview table")
        # Bound metadata even if the fixture has lost its constraints.
        rows = self.db.execute("""
            SELECT CASE WHEN typeof(slot) = 'integer' AND slot = 1
                         AND typeof(revision) = 'integer' AND revision >= 0
                        THEN revision END,
                   CASE WHEN typeof(payload) = 'blob' THEN length(payload) END
            FROM main.preview LIMIT 2
        """).fetchall()
        if not rows:
            raise FileNotFoundError("Missing preview slot")
        revision, size = rows[0]
        if len(rows) != 1 or revision is None or size is None or not 1 <= size <= 8192:
            raise ValueError("Invalid preview slot")
        raw, = self.db.execute("SELECT payload FROM main.preview LIMIT 1").fetchone()
        decode_preview_set(raw)
        return revision, raw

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
                self._read_current()
                changed = self.db.execute(
                    "UPDATE main.preview SET revision = ?, payload = ? "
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
