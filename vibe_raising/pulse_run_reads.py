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
        "binding_id", "pulse_queue", "base_revision", "saved_revisions",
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
    "skipped_rows": ("event_source_progress", "bank_feed", "skipped_rows"),
})


def read_run_status(queryset):
    """Return a display object so projected JSON can never overwrite a worker's checkpoint."""
    fields = ("run_id", "workflow", "domain", "organization_id", "status", "current_step", "step_order",
              "resume_available", "error", "created_at", "updated_at")
    row = _RESULT.annotate(_REQUEST.annotate(queryset.only(*fields))).first()
    if row is None:
        return None
    request = _REQUEST.read(row)
    request["external_context"] = {
        source: {"warnings": warnings} for source in _SOURCES if (warnings := request.pop(f"warnings_{source}", None))
    }
    result = _RESULT.read(row)
    if result.get(OWNER_RESULT_KEY) is None:
        result.pop(OWNER_RESULT_KEY, None)
    result["source_preflight"] = {"checks": result.pop("checks", None) or []}
    result["failure"] = {"code": result.pop("failure_code", None)}
    result["event_source_progress"] = {"bank_feed": {"skipped_rows": result.pop("skipped_rows", None)}}
    return SimpleNamespace(
        **{field: getattr(row, field) for field in fields},
        pk=row.pk, run_request=request, result=result, steps=row.steps, monthly_update_drafts=row.monthly_update_drafts,
        organization=SimpleNamespace(pk=row.organization_id, domain=row.domain) if row.organization_id else None,
    )
