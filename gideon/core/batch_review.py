"""Review a disabled v1 import in memory, outside the pinned demo package."""

from dataclasses import dataclass

from gideon.core.preview_repository import PreviewRepository, PreviewSnapshot, RevisionConflict


@dataclass(frozen=True, slots=True)
class BatchReview:
    selected: PreviewSnapshot
    raw: bytes
    candidate: bytes

    def apply(self, repo: PreviewRepository) -> PreviewSnapshot:
        """Revalidate the exact candidate and use the repository revision CAS."""
        checked = review_import(repo, self.raw, selected=self.selected)
        if type(self.candidate) is not bytes or checked.candidate != self.candidate:
            raise ValueError("Batch review changed")
        return repo.replace(checked.candidate, expected_revision=self.selected.revision)


def review_import(repo: PreviewRepository, raw: bytes, *, selected: PreviewSnapshot) -> BatchReview:
    """Use the existing import rules on a detached draft, then check freshness."""
    draft = PreviewRepository(repo.export_current(selected))
    added = draft.import_set(raw, expected_revision=0)
    candidate = draft.export_current(added)
    if repo.snapshot() is not selected:
        raise RevisionConflict("Preview selection changed")
    return BatchReview(selected, raw, candidate)
