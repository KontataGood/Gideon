"""Explicit one-step undo for a reviewed in-memory import. No history store."""

from collections.abc import Callable
from typing import NamedTuple

from gideon.core.batch_review import BatchReview
from gideon.core.preview_repository import PreviewRepository, PreviewSnapshot, RevisionConflict


class AppliedBatch(NamedTuple):
    snapshot: PreviewSnapshot
    undo: Callable[[], PreviewSnapshot]


def apply_with_undo(repo: PreviewRepository, review: BatchReview) -> AppliedBatch:
    """Capture only this draft and restore its bytes at a new revision if still current."""
    if type(review) is not BatchReview:
        raise ValueError("Invalid batch review")
    previous = repo.export_current(review.selected)
    applied = review.apply(repo)

    def undo() -> PreviewSnapshot:
        if repo.snapshot() is not applied:
            raise RevisionConflict("Batch no longer current")
        return repo.replace(previous, expected_revision=applied.revision)

    return AppliedBatch(applied, undo)
