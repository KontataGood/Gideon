"""Evaluate one synthetic bridge event without subscribing or dispatching."""

from enum import Enum
from typing import NamedTuple

from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.preview_repository import PreviewRepository, PreviewSnapshot
from gideon.core.rule_preview import decode_preview_set, encode_preview_set


class EvaluationStatus(Enum):
    EVALUATED = "evaluated"
    UNSUPPORTED_EVENT = "unsupported_event"
    INVALID_EVENT = "invalid_event"
    INVALID_RULES = "invalid_rules"
    INVALID_REVISION = "invalid_revision"
    SELECTION_CONFLICT = "selection_conflict"
    REVISION_CONFLICT = "revision_conflict"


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


class SnapshotEvaluation(NamedTuple):
    revision: int | None
    status: EvaluationStatus
    matched_ids: tuple[str, ...] = ()


def evaluate_snapshot(snapshot: PreviewSnapshot, event: Event, *,
                      expected_revision: int) -> SnapshotEvaluation:
    """Compare a caller-selected revision without reading or updating a repository."""
    if type(snapshot) is not PreviewSnapshot:
        return SnapshotEvaluation(None, EvaluationStatus.INVALID_RULES)
    revision = snapshot.revision
    if type(revision) is not int or revision < 0:
        return SnapshotEvaluation(None, EvaluationStatus.INVALID_REVISION)
    if type(expected_revision) is not int or expected_revision < 0:
        return SnapshotEvaluation(revision, EvaluationStatus.INVALID_REVISION)
    if revision != expected_revision:
        return SnapshotEvaluation(revision, EvaluationStatus.REVISION_CONFLICT)
    try:
        raw = encode_preview_set(snapshot.entries)
    except ValueError:
        return SnapshotEvaluation(revision, EvaluationStatus.INVALID_RULES)
    result = evaluate_preview(raw, event)
    return SnapshotEvaluation(revision, result.status, result.matched_ids)


def evaluate_current(repository: PreviewRepository, selected: PreviewSnapshot,
                     event: Event) -> SnapshotEvaluation:
    """Require the exact in-memory snapshot current at the locked read."""
    if type(repository) is not PreviewRepository or type(selected) is not PreviewSnapshot:
        return SnapshotEvaluation(None, EvaluationStatus.SELECTION_CONFLICT)
    current = repository.snapshot()
    if selected is not current:
        return SnapshotEvaluation(current.revision, EvaluationStatus.SELECTION_CONFLICT)
    return evaluate_snapshot(current, event, expected_revision=current.revision)
