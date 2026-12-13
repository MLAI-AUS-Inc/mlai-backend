"""Read-only Pulse projections for the worker and scheduled staff alert scan."""

from types import SimpleNamespace

from django.contrib.postgres.fields import ArrayField
from django.db import connections
from django.db.models import Case, CharField, F, Func, JSONField, TextField, Value, When


PULSE_WORKER_VIEW = "pulse-worker-v1"
PULSE_WORKFLOW = "startup_monthly_update"
# Valley drops these top-level keys when it rebuilds local worker state.
PULSE_BACKEND_RESULT_KEYS = ("source_evidence", "update_candidates", "_cancel_backups", "startup_memory")
# Alert classification, incident identity and enrichment never read these
# checkpoints. The worker still needs them to resume a partially written draft.
_PULSE_ALERT_OMIT = PULSE_BACKEND_RESULT_KEYS + (
    "saved_revisions", "evidence_snapshots", "completed_review_shards",
    "curation", "founder_review", "timeline", "completed_curation_batches",
)


def _project_pulse_result(queryset, omit):
    """Remove only named top-level fields, before PostgreSQL sends the JSON."""
    result_type = Func(F("result"), function="jsonb_typeof", output_field=CharField())
    trimmed = Func(
        F("result"),
        Value(list(omit), output_field=ArrayField(TextField())),
        arg_joiner=" - ",
        template="(%(expressions)s)",
        output_field=JSONField(),
    )
    return queryset.defer("result").alias(_pulse_result_type=result_type).annotate(
        _projected_result=Case(
            When(workflow=PULSE_WORKFLOW, _pulse_result_type="object", then=trimmed),
            default=F("result"),
            output_field=JSONField(),
        ),
    )


def _local_result(workflow, result, omit):
    if workflow == PULSE_WORKFLOW and isinstance(result, dict):
        return {key: value for key, value in result.items() if key not in omit}
    return result


def load_pulse_worker_run(queryset):
    """Filter transport-only data without changing the stored run."""
    if connections[queryset.db].vendor == "postgresql":
        projected = _project_pulse_result(queryset, PULSE_BACKEND_RESULT_KEYS).first()
        if projected is not None:
            projected.result = projected._projected_result
        return projected

    # Development SQLite retains the same response shape. The production
    # projection avoids transporting the excluded values from PostgreSQL.
    run = queryset.first()
    if run is not None:
        run.result = _local_result(run.workflow, run.result, PULSE_BACKEND_RESULT_KEYS)
    return run


def iter_staff_alert_runs(queryset):
    """Stream non-saveable views. Incident writes re-read the complete locked run."""
    fields = ("pk", "run_id", "organization_id", "status", "workflow", "created_at", "run_request", "error")
    postgres = connections[queryset.db].vendor == "postgresql"
    if postgres:
        rows = _project_pulse_result(queryset, _PULSE_ALERT_OMIT).values(*fields, "_projected_result")
    else:
        rows = queryset.values(*fields, "result")
    for row in rows.iterator(chunk_size=50):
        if postgres:
            row["result"] = row.pop("_projected_result")
        else:
            row["result"] = _local_result(row["workflow"], row["result"], _PULSE_ALERT_OMIT)
        yield SimpleNamespace(**row)
