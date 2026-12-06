"""Resolve worker acknowledgements from the exact committed draft save."""

from datetime import date

from startup_updates.models import MonthlyUpdateDraft, MonthlyUpdateRevision
from startup_updates.revisions import RevisionConflict


def committed_draft_revisions(run, organization, *, revision_id=None):
    """Resolve and lock the current drafts referenced by this run's save transaction."""
    request = run.run_request or {}
    saves = request.get("saved_revisions") or {}
    months = request.get("draft_months") or []
    if not saves:
        if revision_id is not None:
            raise RevisionConflict("This run has not saved the requested revision.")
        return []
    if set(saves) != set(months):
        raise RevisionConflict("This run has incomplete saved revisions.")
    pinned_snapshots = request.get("evidence_snapshots") or {}
    revisions = MonthlyUpdateRevision.objects.select_related("snapshot").defer(
        "snapshot__payload", "structured_memo", "rendered_markdown",
    )
    pairs = []
    for month in months:
        saved_id = saves[month]["revision_id"]
        if revision_id is not None and saved_id != revision_id:
            continue
        revision = revisions.filter(
            pk=saved_id,
            draft__organization=organization,
            snapshot__organization=organization,
            snapshot__month=date.fromisoformat(month),
            snapshot_id=pinned_snapshots.get(month, {}).get("snapshot_id"),
        ).first()
        if revision is None or (revision.validation or {}).get("run_id") != run.run_id:
            raise RevisionConflict("This run's saved revision no longer matches the pinned evidence.")
        draft_rows = MonthlyUpdateDraft.objects.select_for_update().filter(
            pk=revision.draft_id, organization=organization, month=month,
            current_revision_id=saved_id, run=run,
        )
        if request.get("update_id"):
            draft_rows = draft_rows.filter(pk=request["update_id"])
        if revision_id is None:
            draft_rows = draft_rows.only("pk")
        draft = draft_rows.first()
        if draft is None:
            raise RevisionConflict("The saved draft changed after this run wrote it.")
        pairs.append((draft, revision))
    if revision_id is not None and not pairs:
        raise RevisionConflict("This run has not saved the requested revision.")
    return pairs
