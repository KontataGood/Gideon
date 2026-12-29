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
