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
