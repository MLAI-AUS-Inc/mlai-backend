"""Worker-only projection of source data owned by the Pulse backend."""

from django.contrib.postgres.fields import ArrayField
from django.db import connections
from django.db.models import Case, CharField, F, Func, JSONField, TextField, Value, When


PULSE_WORKER_VIEW = "pulse-worker-v1"
PULSE_WORKFLOW = "startup_monthly_update"
# Valley drops these top-level keys when it rebuilds local worker state.
PULSE_BACKEND_RESULT_KEYS = ("source_evidence", "update_candidates", "_cancel_backups", "startup_memory")


def load_pulse_worker_run(queryset):
    """Filter transport-only data without changing the stored run."""
    if connections[queryset.db].vendor == "postgresql":
        result_type = Func(F("result"), function="jsonb_typeof", output_field=CharField())
        trimmed = Func(
            F("result"),
            Value(list(PULSE_BACKEND_RESULT_KEYS), output_field=ArrayField(TextField())),
            arg_joiner=" - ",
            template="(%(expressions)s)",
            output_field=JSONField(),
        )
        projected = queryset.defer("result").alias(_worker_result_type=result_type).annotate(
            _worker_result=Case(
                When(workflow=PULSE_WORKFLOW, _worker_result_type="object", then=trimmed),
                default=F("result"),
                output_field=JSONField(),
            ),
        ).first()
        if projected is not None:
            projected.result = projected._worker_result
        return projected

    # Development SQLite retains the same response shape. The production
    # projection avoids transporting the excluded values from PostgreSQL.
    run = queryset.first()
    if run is not None and run.workflow == PULSE_WORKFLOW and isinstance(run.result, dict):
        run.result = {key: value for key, value in run.result.items() if key not in PULSE_BACKEND_RESULT_KEYS}
    return run
