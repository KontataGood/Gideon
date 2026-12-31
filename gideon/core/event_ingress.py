"""Local, single-owner ingress for synthetic process events. No dispatch."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from threading import Lock
from typing import NamedTuple
from uuid import UUID, uuid4

from gideon.core.chain_retention import ChainWindow, Denied, Receipt


class Source:
    """Opaque capability held by one host adapter, never read from event data."""

    __slots__ = ()


class Observation:
    """Opaque, session-local retry key. Only an issued instance is recognised."""

    __slots__ = ()


class DeliveryStatus(NamedTuple):
    receive_id: UUID
    received_ns: int
    pending: Receipt | None  # None means already claimed, not executed.


@dataclass
class _Admission:
    ticket: Receipt
    received_ns: int
    lineage: dict[UUID, tuple[str, str, int]] | None = None
    publisher: object | None = None
    published_children: set[UUID] = field(default_factory=set)


class Envelope(NamedTuple):
    receive_id: UUID
    correlation_id: UUID
    received_ns: int
    kind: str
    process: str
    source: str = "autom-task.ProcessWatcher"


class EventIngress:
    def __init__(self, source: Source, kinds: type[Enum], *, clock: Callable[[], int],
                 capacity: int, ttl_ns: int, allow_children: bool = False):
        if type(allow_children) is not bool:
            raise ValueError("allow_children")
        self._allow_children = allow_children
        if type(source) is not Source or not isinstance(kinds, type) or not issubclass(kinds, Enum):
            raise ValueError("source")
        self._source = source
        self._kinds = kinds
        self._window = ChainWindow(clock=clock, capacity=capacity, ttl_ns=ttl_ns)
        self._pending: dict[UUID, tuple[Receipt, Envelope]] = {}
        self._staged: tuple[Observation, str, str] | None = None
        self._accepted: dict[Observation, _Admission] = {}
        self._gate = Lock()
        self._busy = self._closed = self._cleaned = False
        self._bridge_bound = False

    def _bind_bridge(self) -> None:
        """Reserve the only publication route for the lifetime of this ingress."""
        with self._gate:
            if self._closed:
                raise Denied("closed")
            if self._bridge_bound:
                raise Denied("bound")
            if self._busy:
                raise Denied("busy")
            self._bridge_bound = True

    @contextmanager
    def _operation(self) -> Iterator[None]:
        # Never hold the admission lock across injected code such as the clock.
        with self._gate:
            if self._closed:
                raise Denied("closed")
            if self._busy:
                raise Denied("busy")
            self._busy = True
        try:
            yield
        finally:
            with self._gate:
                self._busy = False
                self._closed |= self._window.closed
                closed = self._closed
                if closed:
                    self._cleanup()
        if closed:
            raise Denied("closed")

    def _cleanup(self) -> None:
        if not self._cleaned:
            if not self._window.closed:
                self._window.stop()
            self._staged = None
            self._accepted.clear()
            self._pending.clear()
            self._cleaned = True

    def _prune(self) -> None:
        retained = self._window.retained_roots()
        for uid, (ticket, _) in tuple(self._pending.items()):
            if ticket.root_id not in retained:
                del self._pending[uid]
        for key, record in tuple(self._accepted.items()):
            if record.ticket.root_id not in retained:
                del self._accepted[key]

    def receive(self, source: Source, kind: Enum, label: str, data: dict) -> Receipt:
        """Call once per original observation. Retain the receipt for retries."""
        with self._operation():
            return self._open(*self._validate(source, kind, label, data))[0]

    def prepare(self, source: Source, kind: Enum, label: str, data: dict) -> Observation:
        """Stage one immutable input before delivery. A newer input replaces it."""
        with self._operation():
            kind_name, name = self._validate(source, kind, label, data)
            key = Observation()
            self._staged = key, kind_name, name
            return key

    def deliver(self, source: Source, key: Observation) -> DeliveryStatus:
        """Accept the staged observation once or recover its live status."""
        return self._delivery(source, key, accept=True)[0]

    def _delivery(self, source: Source, key: Observation, *,
                  accept: bool) -> tuple[DeliveryStatus, _Admission]:
        with self._operation():
            if source is not self._source or type(key) is not Observation:
                raise Denied("source")
            if accept and self._staged is not None and self._staged[0] is key:
                _, kind, name = self._staged
                self._staged = None
                try:
                    ticket, now = self._open(kind, name)
                    record = _Admission(ticket, now)
                    if self._allow_children:
                        record.lineage = {ticket.root_id: (kind, name, 0)}
                    self._accepted[key] = record
                except Denied:
                    raise
                except BaseException:
                    self._window.stop()
                    raise
            else:
                record = self._accepted.get(key)
                if record is None:
                    raise Denied("inactive")
                ticket, now = record.ticket, record.received_ns
                try:
                    self._window.check(ticket)
                finally:
                    self._prune()
            pending = ticket if ticket.event_id in self._pending else None
            return DeliveryStatus(ticket.event_id, now, pending), record

    def _validate(self, source: Source, kind: Enum, label: str, data: dict) -> tuple[str, str]:
        if source is not self._source or type(label) is not str or label != "ProcessWatcher":
            raise Denied("source")
        if type(kind) is not self._kinds:
            raise Denied("kind")
        kind_name = kind.name
        if (type(kind_name) is not str or kind_name not in ("PROCESS_STARTED", "PROCESS_STOPPED")
                or self._kinds.__members__.get(kind_name) is not kind):
            raise Denied("kind")
        if type(data) is not dict or len(data) != 1:
            raise Denied("shape")
        key = next(iter(data))
        if type(key) is not str or key != "process":
            raise Denied("shape")
        name = data[key]
        if (type(name) is not str or len(name) > 255 or not name.isprintable()
                or not name.strip() or len(name.encode("utf-8")) > 255):
            raise Denied("process")
        return kind_name, name

    def _open(self, kind_name: str, name: str) -> tuple[Receipt, int]:
        try:
            ticket, now = self._window.open_received(uuid4())
        finally:
            self._prune()
        self._pending[ticket.event_id] = ticket, Envelope(
            ticket.event_id, ticket.root_id, now, kind_name, name,
        )
        return ticket, now

    def append_child(self, source: Source, key: Observation, parent: Receipt,
                     kind: Enum, label: str, data: dict) -> Receipt:
        """Admit one synthetic observation under a previously claimed parent."""
        with self._operation():
            if not self._allow_children or type(key) is not Observation:
                raise Denied("inactive")
            kind_name, name = self._validate(source, kind, label, data)
            record = self._accepted.get(key)
            if record is None or record.lineage is None:
                raise Denied("inactive")
            lineage = record.lineage
            try:
                self._window.check(record.ticket)
                if (type(parent) is not Receipt or type(parent.event_id) is not UUID
                        or parent.event_id not in lineage):
                    raise Denied("cause")
                depth = lineage[parent.event_id][2] + 1
                if any((k, n) == (kind_name, name) for k, n, _ in lineage.values()):
                    raise Denied("repeat")
                if depth > 2:
                    raise Denied("depth")
                if sum(uid in self._pending for uid in lineage) >= 2:
                    raise Denied("full")
                ticket, now = self._window.append_received(record.ticket, parent, uuid4())
            finally:
                self._prune()
            lineage[ticket.event_id] = (kind_name, name, depth)
            self._pending[ticket.event_id] = ticket, Envelope(
                ticket.event_id, ticket.root_id, now, kind_name, name,
            )
            return ticket

    def _child_pending(self, record: _Admission, parent: Receipt, child: Receipt) -> bool:
        with self._operation():
            try:
                self._window.check(parent)
                self._window.check(child)
            finally:
                self._prune()
            if (record.lineage is None or parent.root_id != record.ticket.root_id
                    or child.root_id != parent.root_id or child.cause_id != parent.event_id):
                raise Denied("cause")
            return child.event_id in self._pending

    def claim(self, ticket: Receipt) -> Envelope:
        """Return the frozen snapshot only on the first live delivery attempt."""
        with self._operation():
            return self._claim(ticket)

    def take(self) -> Envelope | None:
        """Claim the oldest pending observation. Never retry a failed claim."""
        with self._operation():
            if not self._pending:
                return None
            ticket, _ = next(iter(self._pending.values()))
            return self._claim(ticket)

    def _claim(self, ticket: Receipt) -> Envelope:
        try:
            self._window.claim(ticket)
        finally:
            self._prune()
        return self._pending.pop(ticket.event_id)[1]

    def stop(self) -> bool:
        """Close admission immediately. False means an operation is still unwinding."""
        with self._gate:
            self._closed = True
            if self._busy:
                return False
            self._cleanup()
            return True
