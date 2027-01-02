"""Dedicated, opt-in bus for flat synthetic IngressBridge signals only."""

from threading import Lock

from gideon.core.chain_retention import Denied
from gideon.core.event import Event
from gideon.core.event_bus import EventBus
from gideon.core.ingress_bridge import ProcessSignal


class PreviewEventBus(EventBus):
    """One independent event per listener. No application subscriptions."""

    def __init__(self):
        super().__init__()
        self._gate = Lock()
        self._active = False

    def publish(self, event: Event):
        with self._gate:
            if self._active:
                raise Denied("busy")
            self._active = True
        try:
            self._publish_once(event)
        finally:
            with self._gate:
                self._active = False

    def _publish_once(self, event: Event):
        if (type(event) is not Event or type(event.type) is not ProcessSignal
                or type(event.data) is not dict or len(event.data) != 1):
            raise ValueError("Invalid preview event")
        key, process = next(iter(event.data.items()))
        if (type(key) is not str or key != "process" or type(process) is not str
                or not 1 <= len(process) <= 255 or not process.isprintable()
                or not process.strip() or len(process.encode("utf-8")) > 255):
            raise ValueError("Invalid preview process")
        signal = event.type
        handlers = (*self._handlers.get(signal, ()), *self._global_handlers)
        for handler in handlers:
            handler(Event(signal, {"process": process}))
