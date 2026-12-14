"""Read a founder-facing Pulse status without loading its evidence."""

from types import SimpleNamespace

from content_factory.run_ownership import OWNER_RESULT_KEY
from startup_updates.preflight import PROVIDERS
from startup_updates.run_projection import RunJSONProjection


_SOURCES = sorted(PROVIDERS | {"google_drive"})
_REQUEST = RunJSONProjection("run_request", {
    **{key: (key,) for key in (
        "target_month", "current_month", "draft_months", "input_sources", "source_preflight_version",
        "skipped_sources", "update_id", "creation_key", "update_date", "narrative_period",
        "binding_id", "source_connection_pins", "organization_id", "pulse_queue", "base_revision", "saved_revisions",
    )},
    **{f"warnings_{source}": ("external_context", source, "warnings") for source in _SOURCES},
})
_RESULT = RunJSONProjection("result", {
    **{key: (key,) for key in (
        "_valley_meta", "_founder_acknowledged", "generated_draft_months", "review_required", "source_warnings", "skipped_sources",
    )},
    OWNER_RESULT_KEY: (OWNER_RESULT_KEY,),
    "checks": ("source_preflight", "checks"),
    "failure_code": ("failure", "code"),
    "failure_kind": ("failure", "kind"),
    "skipped_rows": ("event_source_progress", "bank_feed", "skipped_rows"),
})


_FIELDS = ("run_id", "workflow", "domain", "organization_id", "status", "current_step", "step_order",
           "resume_available", "error", "created_at", "updated_at")


def _status_rows(queryset):
    return _RESULT.annotate(_REQUEST.annotate(queryset.only(*_FIELDS)))


def read_run_status(queryset):
    """Return a display object so projected JSON can never overwrite a worker's checkpoint."""
    row = _status_rows(queryset).first()
    return _status(row) if row is not None else None


def read_run_statuses(queryset, *, limit):
    """Project a bounded history without sending each run's sources to the app."""
    from startup_updates.models import MonthlyUpdateDraft
    runs = [_status(row) for row in _status_rows(queryset)[:limit]]
    stopped = [r for r in runs if r.status in {"failed", "blocked"}]
    if stopped:
        from startup_updates.recovery_access import check_access
        check_access([r for r in stopped if r.resume_available])
        ids = {r.run_request["update_id"] for r in stopped if r.run_request.get("update_id")}
        saved = {pin["revision_id"] for r in stopped for pin in (r.run_request.get("saved_revisions") or {}).values()}
        from django.db.models import Q
        rows = MonthlyUpdateDraft.objects.filter(
            Q(pk__in=ids) | Q(current_revision_id__in=saved), organization_id__in={r.organization_id for r in stopped}
        ).values_list("organization_id", "pk", "month", "current_revision_id")
        revisions = {(org, str(pk)): rev for org, pk, month, rev in rows}
        periods = {(org, str(pk)): str(month)[:7] for org, pk, month, rev in rows}
        retained = {(org, str(month), rev) for org, pk, month, rev in rows}
        for run in stopped:
            run.display_revisions = revisions
            run.display_periods = periods
            run.display_saved = retained
    return runs


def _status(row):
    request = _REQUEST.read(row)
    request["external_context"] = {
        source: {"warnings": warnings} for source in _SOURCES if (warnings := request.pop(f"warnings_{source}", None))
    }
    result = _RESULT.read(row)
    if result.get(OWNER_RESULT_KEY) is None:
        result.pop(OWNER_RESULT_KEY, None)
    result["source_preflight"] = {"checks": result.pop("checks", None) or []}
    result["failure"] = {"code": result.pop("failure_code", None), "kind": result.pop("failure_kind", None)}
    result["event_source_progress"] = {"bank_feed": {"skipped_rows": result.pop("skipped_rows", None)}}
    return SimpleNamespace(
        **{field: getattr(row, field) for field in _FIELDS},
        pk=row.pk, run_request=request, result=result, steps=row.steps, monthly_update_drafts=row.monthly_update_drafts,
        organization=SimpleNamespace(pk=row.organization_id, domain=row.domain) if row.organization_id else None,
    )
