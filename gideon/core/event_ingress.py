"""Local, single-owner ingress for synthetic process events. No dispatch."""

from collections.abc import Callable
from enum import Enum
from typing import NamedTuple
from uuid import UUID, uuid4

from gideon.core.chain_retention import ChainWindow, Denied, Receipt


class Source:
    """Opaque capability held by one host adapter, never read from event data."""

    __slots__ = ()


class Envelope(NamedTuple):
    receive_id: UUID
    correlation_id: UUID
    received_ns: int
    kind: str
    process: str
    source: str = "autom-task.ProcessWatcher"


class EventIngress:
    def __init__(self, source: Source, kinds: type[Enum], *, clock: Callable[[], int],
                 capacity: int, ttl_ns: int):
        if type(source) is not Source or not isinstance(kinds, type) or not issubclass(kinds, Enum):
            raise ValueError("source")
        self._source = source
        self._kinds = kinds
        self._window = ChainWindow(clock=clock, capacity=capacity, ttl_ns=ttl_ns)
        self._pending: dict[UUID, Envelope] = {}

    def _prune(self) -> None:
        retained = self._window.retained_roots()
        for uid in self._pending.keys() - retained:
            del self._pending[uid]

    def receive(self, source: Source, kind: Enum, label: str, data: dict) -> Receipt:
        """Call once per original observation. Retain the receipt for retries."""
        if source is not self._source or type(label) is not str or label != "ProcessWatcher":
            raise Denied("source")
        if type(kind) is not self._kinds or kind.name not in ("PROCESS_STARTED", "PROCESS_STOPPED"):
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

        try:
            ticket, now = self._window.open_received(uuid4())
        finally:
            self._prune()
        self._pending[ticket.event_id] = Envelope(
            ticket.event_id, ticket.root_id, now, kind.name, name,
        )
        return ticket

    def claim(self, ticket: Receipt) -> Envelope:
        """Return the frozen snapshot only on the first live delivery attempt."""
        try:
            self._window.claim(ticket)
        finally:
            self._prune()
        return self._pending.pop(ticket.event_id)

    def stop(self) -> None:
        self._window.stop()
        self._pending.clear()
