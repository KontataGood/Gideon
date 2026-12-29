"""In-memory snapshots of inert rule previews. No execution or persistence."""

from threading import Lock
from typing import NamedTuple

from gideon.core.rule_preview import PreviewEntry, decode_preview_set


class RevisionConflict(Exception):
    """The caller's snapshot is no longer current."""


class PreviewSnapshot(NamedTuple):
    revision: int
    entries: tuple[PreviewEntry, ...]


class PreviewRepository:
    def __init__(self, initial: bytes):
        self._current = PreviewSnapshot(0, decode_preview_set(initial))
        self._lock = Lock()

    def snapshot(self) -> PreviewSnapshot:
        with self._lock:
            return self._current

    def replace(self, raw: bytes, *, expected_revision: int) -> PreviewSnapshot:
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("Invalid expected revision")
        entries = decode_preview_set(raw)
        with self._lock:
            if self._current.revision != expected_revision:
                raise RevisionConflict("Preview revision changed")
            self._current = PreviewSnapshot(expected_revision + 1, entries)
            return self._current
