"""Opt-in synthetic boundary. The host owns one ingress and a dedicated local bus."""

from contextlib import contextmanager
from enum import Enum
from typing import NamedTuple
from threading import Lock
from uuid import UUID

from gideon.core.chain_retention import Denied
from gideon.core.event import Event
from gideon.core.event_bus import EventBus
from gideon.core.event_ingress import EventIngress, Observation, Source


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
                event = Event(type=ProcessSignal[snapshot.kind], data={"process": snapshot.process})
                with self._gate:
                    if self._closed:
                        raise Denied("closed")
                    # Publication admitted. Stop cannot retract this listener snapshot.
                self._bus.publish(event)
                record.publisher = self._publisher
            return status.receive_id

    def stop(self) -> bool:
        """Revoke this session. Retry stop after an admitted call unwinds."""
        with self._gate:
            self._closed = True
            active = self._active
        return self._ingress.stop() and not active
