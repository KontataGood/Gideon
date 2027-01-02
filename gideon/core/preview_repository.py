"""Inert preview snapshots. No filesystem or execution adapter."""

from dataclasses import dataclass, field, replace
from enum import Enum
from threading import Lock
from typing import NamedTuple, Protocol
from weakref import ref

from gideon.core.rule_preview import (
    PreviewEntry, ProcessStartedPreview, decode_preview, decode_preview_set, encode_preview_set,
)


class RevisionConflict(Exception):
    """The caller's snapshot is no longer current."""


class PreviewSnapshot(NamedTuple):
    revision: int
    entries: tuple[PreviewEntry, ...]


def _validate_revision(revision: int, maximum: int | None = None) -> None:
    if type(revision) is not int or revision < 0 or (maximum is not None and revision > maximum):
        raise ValueError("Invalid expected revision")


class AddRule(NamedTuple):
    id: str
    preview: ProcessStartedPreview


class ReplaceRule(NamedTuple):
    id: str
    preview: ProcessStartedPreview


class DeleteRule(NamedTuple):
    id: str


class SetEnabled(NamedTuple):
    id: str
    enabled: bool


RuleEdit = AddRule | ReplaceRule | DeleteRule | SetEnabled


def _edited(entries: tuple[PreviewEntry, ...], edit: RuleEdit) -> bytes:
    if type(edit) not in (AddRule, ReplaceRule, DeleteRule, SetEnabled) or type(edit.id) is not str:
        raise ValueError("Invalid preview edit")
    updated = list(entries)
    if type(edit) is AddRule:
        updated.append(PreviewEntry(edit.id, edit.preview))
    else:
        index = next((i for i, entry in enumerate(entries) if entry.id == edit.id), None)
        if index is None:
            raise ValueError("Unknown preview ID")
        if type(edit) is DeleteRule:
            del updated[index]
        elif type(edit) is ReplaceRule:
            updated[index] = PreviewEntry(edit.id, edit.preview)
        else:
            preview = replace(entries[index].preview, enabled=edit.enabled)
            updated[index] = PreviewEntry(edit.id, preview)
    return encode_preview_set(tuple(updated))


def _disabled_set(raw: bytes) -> tuple[PreviewEntry, ...]:
    return tuple(
        PreviewEntry(entry.id, replace(entry.preview, enabled=False))
        for entry in decode_preview_set(raw)
    )


class PreviewRepository:
    @classmethod
    def draft_from_single(cls, raw: bytes, *, entry_id: str) -> "PreviewRepository":
        """Start at revision zero without a seed rule or inherited enablement."""
        preview = replace(decode_preview(raw), enabled=False)
        return cls(encode_preview_set((PreviewEntry(entry_id, preview),)))

    @classmethod
    def draft_from_set(cls, raw: bytes) -> "PreviewRepository":
        """Import a complete disabled draft, preserving IDs and document order."""
        return cls(encode_preview_set(_disabled_set(raw)))

    def __init__(self, initial: bytes):
        self._current = PreviewSnapshot(0, decode_preview_set(initial))
        self._lock = Lock()

    def snapshot(self) -> PreviewSnapshot:
        with self._lock:
            return self._current

    def export_current(self, selected: PreviewSnapshot) -> bytes:
        """Export only this repository's current selection, without locking the codec."""
        if selected is not self.snapshot():
            raise RevisionConflict("Preview selection changed")
        payload = encode_preview_set(selected.entries)
        if selected is not self.snapshot():
            raise RevisionConflict("Preview selection changed")
        return payload

    def import_single(self, raw: bytes, *, entry_id: str, expected_revision: int) -> PreviewSnapshot:
        """Append one Gideon v1 preview as disabled. Never overwrite an existing ID."""
        _validate_revision(expected_revision)
        candidate = replace(decode_preview(raw), enabled=False)
        return self.edit(AddRule(entry_id, candidate), expected_revision=expected_revision)

    def import_set(self, raw: bytes, *, expected_revision: int) -> PreviewSnapshot:
        """Append a complete disabled Gideon v1 set in one revision."""
        _validate_revision(expected_revision)
        base = self.snapshot()
        if base.revision != expected_revision:
            raise RevisionConflict("Preview revision changed")
        additions = _disabled_set(raw)
        combined = encode_preview_set(base.entries + additions)
        return self.replace(combined, expected_revision=expected_revision)

    def preview_edit(self, change: RuleEdit, *, selected: PreviewSnapshot) -> bytes:
        """Return canonical v1 candidate bytes for evaluation without committing."""
        if self.snapshot() is not selected:
            raise RevisionConflict("Preview selection changed")
        raw = _edited(selected.entries, change)
        if self.snapshot() is not selected:
            raise RevisionConflict("Preview selection changed")
        return raw

    def edit_selected(self, change: RuleEdit, *, selected: PreviewSnapshot) -> PreviewSnapshot:
        """Apply an explicit edit only to the selected in-memory draft."""
        raw = self.preview_edit(change, selected=selected)
        return self.replace(raw, expected_revision=selected.revision)

    def edit(self, change: RuleEdit, *, expected_revision: int) -> PreviewSnapshot:
        _validate_revision(expected_revision)
        base = self.snapshot()
        if base.revision != expected_revision:
            raise RevisionConflict("Preview revision changed")
        raw = _edited(base.entries, change)
        return self.replace(raw, expected_revision=expected_revision)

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


class PreviewEpoch:
    """Identity only. The trusted owner issues a fresh object on each handoff."""

    __slots__ = ()


class EpochPort(Protocol):
    """Each operation must check epoch identity atomically with slot access."""

    def read_for(self, epoch: PreviewEpoch) -> tuple[int, bytes]:
        """Raise PermissionError on retirement."""
        ...

    def compare_exchange_for(
        self, epoch: PreviewEpoch, expected: tuple[int, bytes], replacement: tuple[int, bytes],
    ) -> bool:
        """Return False for a retired epoch or stale pair, without writing."""
        ...


@dataclass(frozen=True, slots=True, eq=False)
class EpochBinding:
    """Opt-in PreviewStore for a shared port. Never fall back to unguarded access."""

    port: EpochPort = field(repr=False)
    epoch: PreviewEpoch = field(repr=False)

    def __post_init__(self):
        if type(self.epoch) is not PreviewEpoch:
            raise ValueError("Invalid preview epoch")

    def read(self) -> tuple[int, bytes]:
        return self.port.read_for(self.epoch)

    def compare_exchange(self, expected: tuple[int, bytes], replacement: tuple[int, bytes]) -> bool:
        return self.port.compare_exchange_for(self.epoch, expected, replacement)


def _read_record(store: PreviewStore, maximum: int | None) -> tuple[int, bytes]:
    return _checked_record(store.read(), maximum)


def _checked_record(record: tuple[int, bytes], maximum: int | None) -> tuple[int, bytes]:
    if type(record) is not tuple or len(record) != 2:
        raise ValueError("Invalid preview record")
    revision, raw = record
    _validate_revision(revision, maximum)
    if type(raw) is not bytes:
        raise ValueError("Invalid preview payload")
    return record


class SlotState(Enum):
    PREVIOUS = "previous"
    EXPECTED = "expected"
    UNEXPECTED = "unexpected"


class Reconciliation(NamedTuple):
    state: SlotState
    snapshot: PreviewSnapshot | None


class UnconfirmedWrite(Exception):
    """Observe the original slot once per explicit call, without writing."""

    def __init__(
        self, store: PreviewStore, previous: tuple[int, bytes], expected: tuple[int, bytes],
        *, max_revision: int | None = None,
    ):
        if max_revision is not None:
            _validate_revision(max_revision)
        self._max_revision = max_revision
        super().__init__("Read preview state before another update")
        self._store = store
        self._previous = _checked_record(previous, max_revision)
        self._expected = _checked_record(expected, max_revision)
        if expected[0] != previous[0] + 1:
            raise ValueError("Invalid preview revision transition")
        decode_preview_set(previous[1])
        decode_preview_set(expected[1])

    def reconcile(self) -> Reconciliation:
        return _observe(_read_record(self._store, self._max_revision), self._previous, self._expected)


def _observe(record, previous, expected) -> Reconciliation:
    revision, raw = record
    snapshot = PreviewSnapshot(revision, decode_preview_set(raw))
    if record == expected:
        return Reconciliation(SlotState.EXPECTED, snapshot)
    if record == previous:
        return Reconciliation(SlotState.PREVIOUS, snapshot)
    return Reconciliation(SlotState.UNEXPECTED, None)


class _Pending(NamedTuple):
    owner: ref["StoredPreviews"]
    error: ref[UnconfirmedWrite]
    previous: tuple[int, bytes]
    expected: tuple[int, bytes]


@dataclass(frozen=True, slots=True, eq=False)
class StoredSelection:
    """Local edit base, not a credential or proof of a previous commit."""

    snapshot: PreviewSnapshot
    _raw: bytes = field(repr=False)
    _session: object = field(repr=False)
    _issued: PreviewSnapshot | None = field(default=None, repr=False)
    _owner: ref["StoredPreviews"] | None = field(default=None, repr=False)


class StoredPreviews:
    def __init__(self, store: PreviewStore, *, max_revision: int | None = None):
        if max_revision is not None:
            _validate_revision(max_revision)
        self._max_revision = max_revision
        self._store = store
        self._session = object()
        self._gate = Lock()
        self._writing = 0
        self._pending: _Pending | None = None

    def snapshot(self) -> PreviewSnapshot:
        revision, raw = _read_record(self._store, self._max_revision)
        return PreviewSnapshot(revision, decode_preview_set(raw))

    def invalidate_selections(self) -> None:
        """Retire edit and recovery handles without cancelling an admitted CAS."""
        with self._gate:
            self._session = object()
            self._pending = None

    def _require_pending(self, error: UnconfirmedWrite) -> _Pending:
        pending = self._pending
        if (self._writing or pending is None or type(error) is not UnconfirmedWrite
                or pending.owner() is not self or pending.error() is not error
                or error._store is not self._store
                or error._previous is not pending.previous or error._expected is not pending.expected
                or error._max_revision is not self._max_revision):
            raise RevisionConflict("No current recovery for this owner")
        return pending

    def reconcile_current(self, error: UnconfirmedWrite) -> Reconciliation:
        """Observe only this owner's latest uncertain CAS, never replay it."""
        with self._gate:
            pending = self._require_pending(error)
        record = _read_record(self._store, self._max_revision)
        result = _observe(record, pending.previous, pending.expected)
        with self._gate:
            self._require_pending(error)
        return result

    def select(self) -> StoredSelection:
        with self._gate:
            if self._writing:
                raise RevisionConflict("Preview write in progress")
            session = self._session
        revision, raw = _read_record(self._store, self._max_revision)
        snapshot = PreviewSnapshot(revision, decode_preview_set(raw))
        with self._gate:
            if session is not self._session:
                raise RevisionConflict("Preview changed during selection")
        return StoredSelection(snapshot, raw, session, snapshot, ref(self))

    def replace_selected(self, raw: bytes, *, selected: StoredSelection) -> PreviewSnapshot:
        """Compare against the original read, even if a later read has the same revision."""
        if (type(selected) is not StoredSelection or selected._issued is None
                or selected.snapshot is not selected._issued
                or selected._owner is None or selected._owner() is not self):
            raise RevisionConflict("Foreign preview selection")
        revision = selected.snapshot.revision
        _validate_revision(revision)
        if decode_preview_set(selected._raw) != selected.snapshot.entries:
            raise RevisionConflict("Invalid preview selection")
        return self._commit(decode_preview_set(raw), (revision, selected._raw), selected)

    def replace(self, raw: bytes, *, expected_revision: int) -> PreviewSnapshot:
        _validate_revision(expected_revision, self._max_revision)
        entries = decode_preview_set(raw)
        revision, old = _read_record(self._store, self._max_revision)
        if revision != expected_revision:
            raise RevisionConflict("Preview revision changed")
        decode_preview_set(old)
        return self._commit(entries, (revision, old))

    def _commit(
        self, entries: tuple[PreviewEntry, ...], previous: tuple[int, bytes],
        selected: StoredSelection | None = None,
    ) -> PreviewSnapshot:
        revision, _ = previous
        _validate_revision(revision + 1, self._max_revision)
        expected = (revision + 1, encode_preview_set(entries))
        # Consume the local generation before any port call, even on lost ACK.
        with self._gate:
            if selected is not None and selected._session is not self._session:
                raise RevisionConflict("Stale or foreign preview selection")
            self._session = generation = object()
            self._pending = None
            self._writing += 1
        try:
            committed = self._store.compare_exchange(previous, expected)
        except Exception:
            # A port failure cannot tell us whether the write took effect.
            committed = None
        finally:
            with self._gate:
                self._writing -= 1
        if committed is False:
            raise RevisionConflict("Preview revision changed")
        if committed is not True:
            error = UnconfirmedWrite(self._store, previous, expected, max_revision=self._max_revision)
            with self._gate:
                if generation is self._session:
                    # Do not keep exception tracebacks alive through the owner.
                    self._pending = _Pending(ref(self), ref(error), previous, expected)
            raise error
        return PreviewSnapshot(revision + 1, entries)
