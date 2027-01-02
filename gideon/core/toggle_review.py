"""One explicit enable/disable decision on an in-memory draft."""

from collections.abc import Callable
from dataclasses import replace
from threading import Lock
from typing import NamedTuple

from gideon.core.batch_undo import AppliedBatch, _with_undo
from gideon.core.event import Event
from gideon.core.preview_repository import (
    PreviewRepository, PreviewSnapshot, RevisionConflict, SetEnabled,
)
from gideon.core.rule_evaluation import Evaluation, EvaluationStatus, evaluate_preview
from gideon.core.rule_preview import encode_preview_set


class ToggleReview(NamedTuple):
    changes: tuple[SetEnabled, ...]
    before: Evaluation
    after: Evaluation
    confirm: Callable[[tuple[SetEnabled, ...]], AppliedBatch]
    cancel: Callable[[], bool]


def _validate(changes, count):
    if type(changes) is not tuple or not 1 <= len(changes) <= count:
        raise ValueError("Invalid selection")
    flags = {}
    for change in changes:
        if (type(change) is not SetEnabled or type(change.id) is not str
                or not 1 <= len(change.id) <= 32 or type(change.enabled) is not bool
                or change.id in flags):
            raise ValueError("Invalid toggle")
        flags[change.id] = change.enabled
    return flags


def review_toggles(repo: PreviewRepository, changes: tuple[SetEnabled, ...],
                   event: Event, *, selected: PreviewSnapshot) -> ToggleReview:
    previous = repo.export_current(selected)
    count = len(selected.entries)
    flags = _validate(changes, count)
    if flags.keys() - {item.id for item in selected.entries}:
        raise ValueError("Unknown selection")
    entries = tuple(
        replace(item, preview=replace(item.preview, enabled=flags[item.id]))
        if item.id in flags else item for item in selected.entries
    )
    candidate = encode_preview_set(entries)
    if candidate == previous:
        raise ValueError("No changes")
    if type(event) is not Event or type(event.data) is not dict or len(event.data) != 1:
        raise ValueError("Invalid preview event")
    event = replace(event, data=event.data.copy())
    before = evaluate_preview(previous, event)
    after = evaluate_preview(candidate, event)
    if any(result.status is not EvaluationStatus.EVALUATED for result in (before, after)):
        raise ValueError("Invalid preview event")
    if repo.snapshot() is not selected:
        raise RevisionConflict("Draft changed during review")

    gate = Lock()
    pending = True

    def consume() -> bool:
        nonlocal pending
        with gate:
            if not pending:
                return False
            pending = False
            return True

    def confirm(approved: tuple[SetEnabled, ...]) -> AppliedBatch:
        _validate(approved, count)
        if approved != changes:
            raise ValueError("Selection differs from review")
        if not consume() or repo.snapshot() is not selected:
            raise RevisionConflict("Review expired")
        applied = repo.replace(candidate, expected_revision=selected.revision)
        return _with_undo(repo, previous, applied)

    return ToggleReview(changes, before, after, confirm, consume)
