from collections import defaultdict
from typing import Callable

from gideon.core.event import Event
from gideon.core.event_type import EventType


class EventBus:
    """
    Центральная шина событий Gideon.

    Компоненты могут подписываться на конкретные
    события или на все события системы.
    """

    def __init__(self):
        self._handlers = defaultdict(list)
        self._global_handlers = []

    def subscribe(
        self,
        event_type: EventType,
        handler: Callable[[Event], None],
    ):
        """Подписывает обработчик на конкретный тип события."""

        self._handlers[event_type].append(handler)

    def subscribe_all(
        self,
        handler: Callable[[Event], None],
    ):
        """Подписывает обработчик на все события."""

        self._global_handlers.append(handler)

    def unsubscribe(self, event_type: EventType, handler: Callable[[Event], None]):
        """Снимает одну подписку. Повторное снятие отсутствующей безопасно."""
        handlers = self._handlers.get(event_type)
        if handlers and handler in handlers:
            handlers.remove(handler)
            if not handlers:
                del self._handlers[event_type]

    def unsubscribe_all(self, handler: Callable[[Event], None]):
        """Снимает одну глобальную подписку."""
        if handler in self._global_handlers:
            self._global_handlers.remove(handler)

    def publish(self, event: Event):
        """Изменения подписок вступают в силу со следующей публикации."""
        handlers = (*self._handlers.get(event.type, ()), *self._global_handlers)
        first_error = None
        for handler in handlers:
            try:
                handler(event)
            except Exception as error:
                if event.type is not EventType.SYSTEM_STOPPED:
                    raise
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error
