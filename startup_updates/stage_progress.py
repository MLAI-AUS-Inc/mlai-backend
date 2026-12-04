"""Checkpoint numeric stage progress independently of the Pulse run snapshot."""

from django.db.models import Case, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from content_factory.run_ownership import OWNER_RESULT_KEY
from startup_updates.revisions import RevisionConflict
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus, ContentFactoryRunStep, ContentFactoryStepStatus


STAGE_PROGRESS_PROTOCOL = 1
STAGE_PROGRESS_TYPE = "pulse_stage_progress_v1"
STAGE_PROGRESS_UNITS = frozenset({"sources", "batches", "documents", "periods", "claims"})
_FIELDS = frozenset({"transition", "step", "sequence", "completed", "total", "unit"})


def validate_stage_progress(data):
    """An observation carries only bounded numeric counters for one step."""
    step = data.get("step")
    sequence = data.get("sequence")
    completed = data.get("completed")
    total = data.get("total")
    unit = data.get("unit")
    if (
        set(data) == _FIELDS
        and isinstance(step, str) and 0 < len(step) <= 120
        and type(sequence) is int and 0 < sequence < 2**63
        and type(completed) is int and 0 <= completed < 2**63
        and (total is None or (type(total) is int and completed <= total < 2**63))
        and isinstance(unit, str) and unit in STAGE_PROGRESS_UNITS
    ):
        return data
    raise ValidationError("Invalid Pulse stage-progress observation.")


def _is_stage_progress(artifact):
    return isinstance(artifact, dict) and artifact.get("type") == STAGE_PROGRESS_TYPE


def stage_progress_marker(artifacts):
    """Read the dedicated small marker beside other step artifacts."""
    return next((artifact for artifact in artifacts or [] if _is_stage_progress(artifact)), None)


def merge_stage_progress_artifact(artifacts, marker):
    """Preserve other artifact entries and replace only the server-owned marker."""
    merged = [artifact for artifact in artifacts or [] if not _is_stage_progress(artifact)]
    if marker:
        merged.append(marker)
    return merged


def save_stage_progress(run_id, data, token):
    """Accept forward progress under the current execution and step row lock."""
    run = get_object_or_404(
        ContentFactoryRun.objects.select_for_update().only(
            "status", "current_step", "step_order", "updated_at",
        ).annotate(
            progress_execution=KeyTextTransform("token", KeyTransform("_pulse_execution", "result")),
            admitted_owner=Case(When(result__has_key=OWNER_RESULT_KEY, then=Value(True)), default=Value(False)),
            held=KeyTransform("held", KeyTransform("pulse_queue", "run_request")),
        ),
        run_id=run_id,
        workflow="startup_monthly_update",
    )
    if run.admitted_owner:
        raise RevisionConflict("The backend owns progress for this run.")
    if run.held is True:
        raise RevisionConflict("This draft is waiting for another month to finish.")
    if not token or run.progress_execution is None or token != str(run.progress_execution):
        raise RevisionConflict("This worker execution was superseded.")
    if run.status not in {ContentFactoryRunStatus.QUEUED, ContentFactoryRunStatus.RUNNING}:
        raise RevisionConflict("This run is no longer accepting work.")
    step_key = data["step"]
    if run.current_step != step_key:
        raise RevisionConflict("The observed step is no longer current.")
    step_order = run.step_order or []
    step, _ = ContentFactoryRunStep.objects.get_or_create(run=run, step_key=step_key, defaults={
        "display_order": step_order.index(step_key) if step_key in step_order else len(step_order),
        "status": ContentFactoryStepStatus.RUNNING,
    })
    fields = {name: data[name] for name in ("sequence", "completed", "total", "unit")}
    previous = stage_progress_marker(step.artifacts)
    if previous and previous["execution"] == token:
        if data["sequence"] <= previous["sequence"]:
            if data["sequence"] == previous["sequence"] and any(previous[key] != value for key, value in fields.items()):
                raise RevisionConflict("This progress sequence already identifies a different observation.")
            return run
        if data["unit"] != previous["unit"] or data["completed"] < previous["completed"]:
            raise RevisionConflict("This observation would rewind the step's recorded progress.")
    step.artifacts = merge_stage_progress_artifact(step.artifacts, {
        "type": STAGE_PROGRESS_TYPE, "execution": token,
        **fields, "observed_at": timezone.now().isoformat(),
    })
    step.save(update_fields=["artifacts"])
    return run
