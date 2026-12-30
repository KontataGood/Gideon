"""Opt-in synthetic boundary. The host owns one ingress and a dedicated local bus."""

from contextlib import contextmanager
from enum import Enum
from typing import NamedTuple
from threading import Lock
from uuid import UUID

from gideon.core.chain_retention import Denied, Receipt
from gideon.core.event import Event
from gideon.core.event_bus import EventBus
from gideon.core.event_ingress import Envelope, EventIngress, Observation, Source


class ProcessSignal(Enum):
    PROCESS_STARTED = "process_started"
    PROCESS_STOPPED = "process_stopped"


class Publication(Enum):
    ACCEPTED = "accepted"
    PUBLISHED = "published"
    UNKNOWN = "unknown"


class BridgeReceipt(NamedTuple):
    receive_id: UUID
    publication: Publication


class IngressBridge:
    def __init__(self, ingress: EventIngress, bus: EventBus):
        self._ingress = ingress
        self._bus = bus
        self._publisher = object()
        self._gate = Lock()
        self._active = self._closed = False
        ingress._bind_bridge()

    @contextmanager
    def _operation(self):
        with self._gate:
            if self._closed:
                raise Denied("closed")
            if self._active:
                raise Denied("busy")
            self._active = True
        try:
            yield
        finally:
            with self._gate:
                self._active = False

    def receipt(self, source: Source, key: Observation) -> BridgeReceipt:
        """Read a live admission without opening, claiming or publishing it."""
        with self._operation():
            status, record = self._ingress._delivery(source, key, accept=False)
            if status.pending is not None:
                state = Publication.ACCEPTED
            elif record.publisher is self._publisher:
                state = Publication.PUBLISHED
            else:
                state = Publication.UNKNOWN
            return BridgeReceipt(status.receive_id, state)

    def forward(self, source: Source, key: Observation) -> UUID:
        """Return the receipt ID only. A claimed delivery is never replayed."""
        with self._operation():
            status, record = self._ingress._delivery(source, key, accept=True)
            if status.pending is not None:
                snapshot = self._ingress.claim(status.pending)
                # Recheck the live root after handoff, without accepting a new delivery.
                self._ingress._delivery(source, key, accept=False)
                self._publish(snapshot)
                record.publisher = self._publisher
            return status.receive_id

    def forward_child(self, source: Source, key: Observation, parent: Receipt,
                      child: Receipt) -> BridgeReceipt:
        """Publish once after this route confirmed the original parent."""
        with self._operation():
            _, record = self._ingress._delivery(source, key, accept=False)
            pending = self._ingress._child_pending(record, parent, child)
            if (record.publisher is not self._publisher
                    or (parent is not record.ticket and parent.event_id not in record.published_children)):
                raise Denied("unpublished parent")
            if pending:
                snapshot = self._ingress.claim(child)
                self._ingress._child_pending(record, parent, child)  # recheck TTL after handoff
                self._publish(snapshot)
                record.published_children.add(child.event_id)
            state = (Publication.PUBLISHED if child.event_id in record.published_children
                     else Publication.UNKNOWN)
            return BridgeReceipt(child.event_id, state)

    def _publish(self, snapshot: Envelope) -> None:
        event = Event(type=ProcessSignal[snapshot.kind], data={"process": snapshot.process})
        with self._gate:
            if self._closed:
                raise Denied("closed")
            # Publication admitted. Stop cannot retract this listener snapshot.
        self._bus.publish(event)

    def stop(self) -> bool:
        """Revoke this session. Retry stop after an admitted call unwinds."""
        with self._gate:
            self._closed = True
            active = self._active
        return self._ingress.stop() and not active
