"""Pure fixed-interval simulation. No timer, queue, rule binding or dispatch."""

from dataclasses import dataclass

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

    def __post_init__(self):
        _tick(self.first_ns)
        _tick(self.period_ns)
        if self.period_ns == 0:
            raise ValueError("Positive period required")
        if self.through_ns is not None:
            _tick(self.through_ns)

    def _count(self, end: int | None) -> int:
        if end is None or end < self.first_ns:
            return 0
        return 1 + (end - self.first_ns) // self.period_ns

    def advance(self, now_ns: int) -> IntervalStep:
        _tick(now_ns)
        if self.through_ns is not None and now_ns < self.through_ns:
            raise ValueError("Virtual time moved backwards")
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
