"""Pure fixed-interval simulation. No timer, queue, rule binding or dispatch."""

from dataclasses import dataclass, field, replace

_MAX_NS = (1 << 63) - 1


def _tick(value: int) -> None:
    if type(value) is not int or not 0 <= value <= _MAX_NS:
        raise ValueError("Invalid virtual time")


@dataclass(frozen=True, slots=True)
class IntervalStep:
    cursor: "IntervalPreview"
    latest_ns: int | None
    skipped: int


@dataclass(frozen=True, slots=True)
class IntervalPreview:
    """A single virtual timeline. Pass the returned cursor to the next step."""

    first_ns: int
    period_ns: int
    through_ns: int | None = None
    deferred_at_ns: int | None = field(default=None, kw_only=True)

    def __post_init__(self):
        _tick(self.first_ns)
        _tick(self.period_ns)
        if self.period_ns == 0:
            raise ValueError("Positive period required")
        if self.through_ns is not None:
            _tick(self.through_ns)
        if self.deferred_at_ns is not None:
            _tick(self.deferred_at_ns)
            if self._count(self.deferred_at_ns) <= self._count(self.through_ns):
                raise ValueError("No sample to defer")

    def _count(self, end: int | None) -> int:
        if end is None or end < self.first_ns:
            return 0
        return 1 + (end - self.first_ns) // self.period_ns

    def advance(self, now_ns: int) -> IntervalStep:
        _tick(now_ns)
        if self.through_ns is not None and now_ns < self.through_ns:
            raise ValueError("Virtual time moved backwards")
        if self.deferred_at_ns is not None and now_ns != self.deferred_at_ns:
            raise ValueError("Drain deferred samples at the original tick")
        total = self._count(now_ns)
        new = total - self._count(self.through_ns)
        cursor = IntervalPreview(self.first_ns, self.period_ns, now_ns)
        if not new:
            return IntervalStep(cursor, None, 0)
        latest = self.first_ns + (total - 1) * self.period_ns
        return IntervalStep(cursor, latest, new - 1)


@dataclass(frozen=True, slots=True)
class IntervalSample:
    latest_ns: int | None
    skipped: int


class SessionPreview:
    """Single-owner simulation. Only the period survives restore."""

    def __init__(self, period_ns: int):
        _tick(period_ns)
        if not period_ns:
            raise ValueError("Positive period required")
        self._period = period_ns
        self.restore()

    def restore(self) -> None:
        self._session = None
        self._cursor = None

    def begin(self, *, base_ns: int) -> object:
        """Explicitly anchor a fresh session. The base itself is not due."""
        if self._session is not None:
            raise RuntimeError("Session already active")
        _tick(base_ns)
        self._cursor = IntervalPreview(base_ns + self._period, self._period, base_ns)
        self._session = object()
        return self._session

    def advance(self, session: object, now_ns: int) -> IntervalSample:
        if self._cursor is None or session is not self._session:
            raise RuntimeError("Inactive session")
        step = self._cursor.advance(now_ns)
        self._cursor = step.cursor
        return IntervalSample(step.latest_ns, step.skipped)


class StagedPreview:
    """One sequential owner. Keep at most one unissued interval sample."""

    def __init__(self, period_ns: int):
        self._preview = SessionPreview(period_ns)
        self._revision = 0
        self._session = None
        self._pending: tuple[object, IntervalSample] | None = None

    @property
    def revision(self) -> int:
        return self._revision

    def begin(self, *, base_ns: int, expected_revision: int) -> object:
        self._check_revision(expected_revision)
        self._session = self._preview.begin(base_ns=base_ns)
        return self._session

    def _check_revision(self, expected: int) -> None:
        if type(expected) is not int or expected < 0:
            raise ValueError("Invalid revision")
        if expected != self._revision:
            raise RuntimeError("Revision conflict")

    def _check_session(self, session: object) -> None:
        if self._session is None or session is not self._session:
            raise RuntimeError("Inactive session")

    def prepare(self, session: object, now_ns: int) -> object | None:
        self._check_session(session)
        if self._pending is not None:
            raise RuntimeError("Sample already pending")
        sample = self._preview.advance(session, now_ns)
        if sample.latest_ns is None:
            return None
        token = object()
        self._pending = token, sample
        return token

    def issue(self, session: object, token: object) -> IntervalSample:
        self._check_session(session)
        if self._pending is None or token is not self._pending[0]:
            raise RuntimeError("Inactive sample")
        _, sample = self._pending
        self._pending = None
        return sample

    def revoke(self, session: object) -> None:
        self._check_session(session)
        self._preview.restore()
        self._session = self._pending = None

    def replace_period(self, session: object, period_ns: int, *, expected_revision: int) -> int:
        self._check_session(session)
        self._check_revision(expected_revision)
        candidate = SessionPreview(period_ns)
        self.revoke(session)
        self._preview = candidate
        self._revision += 1
        return self._revision


_MAX_SCHEDULES = 16


@dataclass(frozen=True, slots=True)
class IntervalBatch:
    cursors: tuple[tuple[int, IntervalPreview], ...]
    issued: tuple[tuple[int, IntervalSample], ...]
    deferred: int


def preview_intervals(cursors: tuple[tuple[int, IntervalPreview], ...],
                      now_ns: int, *, budget: int) -> IntervalBatch:
    """Preview one virtual tick. Drain deferred slots at the same tick."""
    _tick(now_ns)
    if type(budget) is not int or not 1 <= budget <= _MAX_SCHEDULES:
        raise ValueError("Invalid preview budget")
    if type(cursors) is not tuple or not 1 <= len(cursors) <= _MAX_SCHEDULES:
        raise ValueError("Invalid schedule count")
    updated = {}
    due = []
    for entry in cursors:
        if type(entry) is not tuple or len(entry) != 2:
            raise ValueError("Invalid schedule entry")
        slot, cursor = entry
        if (type(slot) is not int or not 0 <= slot < _MAX_SCHEDULES
                or slot in updated or type(cursor) is not IntervalPreview):
            raise ValueError("Invalid schedule slot")
        step = cursor.advance(now_ns)
        if step.latest_ns is None:
            updated[slot] = step.cursor
        else:
            updated[slot] = cursor
            due.append((step.latest_ns, slot, step))

    issued = []
    due.sort()
    for _, slot, _ in due[budget:]:
        updated[slot] = replace(updated[slot], deferred_at_ns=now_ns)
    for latest, slot, step in due[:budget]:
        updated[slot] = step.cursor
        issued.append((slot, IntervalSample(latest, step.skipped)))
    return IntervalBatch(tuple(sorted(updated.items())), tuple(issued), len(due) - len(issued))
