"""Inert preview snapshots. No filesystem or execution adapter."""

from threading import Lock
from typing import NamedTuple, Protocol

from gideon.core.rule_preview import PreviewEntry, decode_preview_set, encode_preview_set


class RevisionConflict(Exception):
    """The caller's snapshot is no longer current."""


class PreviewSnapshot(NamedTuple):
    revision: int
    entries: tuple[PreviewEntry, ...]


def _validate_revision(revision: int) -> None:
    if type(revision) is not int or revision < 0:
        raise ValueError("Invalid expected revision")


class PreviewRepository:
    def __init__(self, initial: bytes):
        self._current = PreviewSnapshot(0, decode_preview_set(initial))
        self._lock = Lock()

    def snapshot(self) -> PreviewSnapshot:
        with self._lock:
            return self._current

    def replace(self, raw: bytes, *, expected_revision: int) -> PreviewSnapshot:
        _validate_revision(expected_revision)
        entries = decode_preview_set(raw)
        with self._lock:
            if self._current.revision != expected_revision:
                raise RevisionConflict("Preview revision changed")
            self._current = PreviewSnapshot(expected_revision + 1, entries)
            return self._current


class PreviewStore(Protocol):
    """One trusted slot. Revision and bytes form a single atomic record."""

    def read(self) -> tuple[int, bytes]: ...

    def compare_exchange(self, expected: tuple[int, bytes], replacement: tuple[int, bytes]) -> bool:
        """True on commit, False on conflict. Raise on failure or lost acknowledgement."""
        ...


class UnconfirmedWrite(Exception):
    """Read the slot again before deciding how to proceed."""


class StoredPreviews:
    def __init__(self, store: PreviewStore):
        self._store = store

    def snapshot(self) -> PreviewSnapshot:
        revision, raw = self._store.read()
        _validate_revision(revision)
        return PreviewSnapshot(revision, decode_preview_set(raw))

    def replace(self, raw: bytes, *, expected_revision: int) -> PreviewSnapshot:
        _validate_revision(expected_revision)
        entries = decode_preview_set(raw)
        payload = encode_preview_set(entries)
        revision, old = self._store.read()
        _validate_revision(revision)
        if revision != expected_revision:
            raise RevisionConflict("Preview revision changed")
        decode_preview_set(old)
        try:
            committed = self._store.compare_exchange((revision, old), (revision + 1, payload))
        except OSError:
            committed = None
        if committed is False:
            raise RevisionConflict("Preview revision changed")
        if committed is not True:
            raise UnconfirmedWrite("Read preview state before another update")
        return PreviewSnapshot(revision + 1, entries)
