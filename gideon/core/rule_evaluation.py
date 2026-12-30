"""Evaluate one synthetic bridge event without subscribing or dispatching."""

from enum import Enum
from typing import NamedTuple

from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.rule_preview import decode_preview_set


class EvaluationStatus(Enum):
    EVALUATED = "evaluated"
    UNSUPPORTED_EVENT = "unsupported_event"
    INVALID_EVENT = "invalid_event"
    INVALID_RULES = "invalid_rules"


class Evaluation(NamedTuple):
    status: EvaluationStatus
    matched_ids: tuple[str, ...] = ()


def evaluate_preview(raw: bytes, event: Event) -> Evaluation:
    """Match enabled v1 entries in document order, with no partial results."""
    if type(event) is not Event:
        return Evaluation(EvaluationStatus.INVALID_EVENT)
    if event.type is not ProcessSignal.PROCESS_STARTED:
        return Evaluation(EvaluationStatus.UNSUPPORTED_EVENT)
    data = event.data
    if type(data) is not dict or len(data) != 1:
        return Evaluation(EvaluationStatus.INVALID_EVENT)
    key, name = next(iter(data.items()))
    if (type(key) is not str or key != "process" or type(name) is not str
            or len(name) > 255 or not name.isprintable() or not name.strip()
            or len(name.encode("utf-8")) > 255):
        return Evaluation(EvaluationStatus.INVALID_EVENT)
    try:
        entries = decode_preview_set(raw)
    except ValueError:
        return Evaluation(EvaluationStatus.INVALID_RULES)
    matches = tuple(item.id for item in entries
                    if item.preview.enabled and item.preview.process == name)
    return Evaluation(EvaluationStatus.EVALUATED, matches)
