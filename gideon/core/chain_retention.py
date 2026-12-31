"""Single-owner event lineage window. No payloads, dispatch or background work."""

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID


class Denied(ValueError):
    """Admission or liveness check failed."""


@dataclass(frozen=True, slots=True)
class Receipt:
    root_id: UUID
    event_id: UUID
    cause_id: UUID | None


@dataclass
class _Entry:
    expires: int
    events: dict[UUID, Receipt]
    claimed: set[UUID] = field(default_factory=set)
    finished: bool = False


def _tick(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**63


class ChainWindow:
    """Trusted ingress supplies stable UUIDs and original monotonic nanoseconds."""

    def __init__(self, *, clock: Callable[[], int], capacity: int, ttl_ns: int):
        if type(capacity) is not int or not 1 <= capacity <= 4096:
            raise ValueError("capacity")
        if not _tick(ttl_ns) or not ttl_ns:
            raise ValueError("ttl_ns")
        self._clock = clock
        self._capacity = capacity
        self._ttl = ttl_ns
        self._last = 0
        self._entries: dict[UUID, _Entry] = {}
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def stop(self) -> None:
        self._closed = True
        self._entries.clear()

    def sweep(self) -> int:
        if self._closed:
            raise Denied("closed")
        try:
            now = self._clock()
        except Exception:
            now = None
        except BaseException:
            # Preserve cancellation or interruption, but retire unverified receipts.
            self.stop()
            raise
        # The injected clock can retire the window before returning a valid tick.
        if self._closed:
            raise Denied("closed")
        if not _tick(now) or now < self._last:
            self.stop()
            raise Denied("clock")
        self._last = now
        expired = [key for key, entry in self._entries.items() if now >= entry.expires]
        for key in expired:
            del self._entries[key]
        return len(expired)

    def retained_roots(self) -> frozenset[UUID]:
        """IDs remaining after the last operation, for pruning companion state."""
        return frozenset(self._entries)

    def _fresh(self, uid: UUID) -> None:
        if type(uid) is not UUID or uid.version != 4:
            raise Denied("id")
        if any(uid in entry.events for entry in self._entries.values()):
            raise Denied("repeat")

    def open(self, uid: UUID, issued_ns: int) -> Receipt:
        self.sweep()
        if not _tick(issued_ns) or not 0 <= self._last - issued_ns < self._ttl:
            raise Denied("stale")
        return self._insert(uid, issued_ns)

    def open_received(self, uid: UUID) -> tuple[Receipt, int]:
        """Sample the host clock once for both admission and receive time."""
        self.sweep()
        return self._insert(uid, self._last), self._last

    def _insert(self, uid: UUID, issued_ns: int) -> Receipt:
        self._fresh(uid)
        if len(self._entries) >= self._capacity:
            raise Denied("full")
        root = Receipt(uid, uid, None)
        self._entries[uid] = _Entry(issued_ns + self._ttl, {uid: root})
        return root

    def _active(self, item: Receipt) -> _Entry:
        self.sweep()
        if type(item) is not Receipt or type(item.root_id) is not UUID:
            raise Denied("inactive")
        entry = self._entries.get(item.root_id)
        if (entry is None or entry.finished or type(item.event_id) is not UUID
                or entry.events.get(item.event_id) is not item):
            raise Denied("inactive")
        return entry

    def check(self, item: Receipt) -> None:
        """Recheck immediately before use, including after any delay."""
        self._active(item)

    def claim(self, item: Receipt) -> None:
        """Reserve one delivery attempt. Failure does not imply a retry."""
        entry = self._active(item)
        if item.event_id in entry.claimed:
            raise Denied("claimed")
        entry.claimed.add(item.event_id)

    def _root(self, root: Receipt) -> _Entry:
        entry = self._active(root)
        if root.cause_id is not None:
            raise Denied("root")
        return entry

    def append(self, root: Receipt, parent: Receipt, uid: UUID) -> Receipt:
        entry = self._root(root)
        if (type(parent) is not Receipt or type(parent.event_id) is not UUID
                or entry.events.get(parent.event_id) is not parent):
            raise Denied("cause")
        if parent.event_id not in entry.claimed:
            raise Denied("unclaimed")
        self._fresh(uid)
        if len(entry.events) >= 4:
            raise Denied("budget")
        item = Receipt(root.root_id, uid, parent.event_id)
        entry.events[uid] = item
        return item

    def append_received(self, root: Receipt, parent: Receipt, uid: UUID) -> tuple[Receipt, int]:
        """Use the same clock sample that admitted the child."""
        item = self.append(root, parent, uid)
        return item, self._last

    def finish(self, root: Receipt) -> None:
        """Retain identifiers against replay until the original expiry."""
        self._root(root).finished = True
