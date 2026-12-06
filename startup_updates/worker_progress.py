"""Small Pulse transitions that remain writable when a full snapshot cannot fit."""

from io import BytesIO

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ParseError, UnsupportedMediaType, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from content_factory.run_ownership import OWNER_RESULT_KEY
from startup_updates.execution import PULSE_CHECKPOINT_SIZE_ERROR, validate_execution
from startup_updates.revisions import RevisionConflict
from startup_updates.stage_progress import save_stage_progress, validate_stage_progress
from startup_updates.worker_receipts import committed_draft_revisions
from workflow_runs.models import (
    ContentFactoryRun, ContentFactoryRunStatus, ContentFactoryRunStep, ContentFactoryRunStepAttempt,
    ContentFactoryStepStatus,
)


PROGRESS_PROTOCOL = 1
# Valley sends {"transition": "heartbeat"} every 30 seconds while it holds a run.
HEARTBEAT_PROTOCOL = 1
MAX_PROGRESS_BYTES = 64 * 1024


def _progress_payload(request):
    if (request.content_type or "").partition(";")[0].strip().lower() != "application/json":
        raise UnsupportedMediaType(request.content_type)
    stream = request.stream
    body = stream.read(MAX_PROGRESS_BYTES + 1) if stream else b""
    if len(body) > MAX_PROGRESS_BYTES:
        raise ParseError("Pulse progress payload exceeds 64 KiB.")
    data = JSONParser().parse(BytesIO(body), parser_context={"encoding": "utf-8"})
    if not isinstance(data, dict):
        raise ValidationError("Pulse progress requires a JSON object.")
    transition = data.get("transition")
    if transition == "stage_progress":
        return validate_stage_progress(data)
    if transition in {"checkpoint_rejected", "heartbeat"} and set(data) == {"transition"}:
        return data
    revision_ids = data.get("revision_ids")
    if (
        transition == "draft_saved"
        and set(data) == {"transition", "revision_ids"}
        and isinstance(revision_ids, list)
        and 0 < len(revision_ids) <= 64
        and all(type(value) is int and 0 < value < 2**63 for value in revision_ids)
        and len(set(revision_ids)) == len(revision_ids)
    ):
        return data
    raise ValidationError("Invalid Pulse progress transition.")


def _advance_saved_draft(run, organization, revision_ids):
    revisions = committed_draft_revisions(run, organization)
    if {revision.pk for _, revision in revisions} != set(revision_ids):
        raise RevisionConflict("The saved-draft checkpoint does not match this run's committed revisions.")
    if run.current_step == "groundedness_review":
        return
    if run.current_step != "draft_generation":
        raise RevisionConflict("This run is no longer waiting to acknowledge draft generation.")

    _finish_current_step(run, status=ContentFactoryStepStatus.COMPLETED, message="Saved an evidence-bound draft.")
    # This is the durable review intent. If the worker exits before enqueueing,
    # stale-run recovery can pick up this step using the committed receipt.
    run.current_step = "groundedness_review"
    run.save(update_fields=["current_step", "updated_at"])


def _record_rejected_checkpoint(run):
    if (run.run_request or {}).get("saved_revisions"):
        message = "Your draft is saved. MLAI paused while recording its factual review progress."
    else:
        message = "MLAI paused this update at a processing limit. Your progress is saved."
    result = dict(run.result or {})
    meta = dict(result.get("_valley_meta") or {})
    meta.update(lease_owner=None, lease_expires_at=None)
    result["_valley_meta"] = meta
    result["failure"] = {
        "code": PULSE_CHECKPOINT_SIZE_ERROR,
        "step": run.current_step,
        "retryable": False,
    }
    run.result = result
    run.status = ContentFactoryRunStatus.BLOCKED
    run.resume_available = True
    run.error = message
    run.save(update_fields=["result", "status", "resume_available", "error", "updated_at"])
    _finish_current_step(run, status=ContentFactoryStepStatus.BLOCKED, message=message, error=message)
    if run.organization_id:
        from content_factory.founder_journey_alerts import queue_founder_journey_alert

        transaction.on_commit(
            lambda: queue_founder_journey_alert(organization=run.organization, alert_reason="run_blocked", run=run),
            robust=True,
        )


def _finish_current_step(run, *, status, message, error=""):
    step = ContentFactoryRunStep.objects.filter(run=run, step_key=run.current_step).only("attempts").first()
    if step is None:
        return
    outcome = {"status": status, "message": message, "error": error, "completed_at": timezone.now()}
    ContentFactoryRunStep.objects.filter(pk=step.pk).update(**outcome)
    ContentFactoryRunStepAttempt.objects.filter(
        step=step, attempt=step.attempts, status=ContentFactoryStepStatus.RUNNING,
    ).update(**outcome)


@transaction.atomic
def apply_pulse_progress(request, run_id):
    from django.shortcuts import get_object_or_404
    from startup_updates.activity_scope import require_month_source_contract
    from startup_updates.api_views import _locked_pipeline_run_context, _slack_authority_error_response
    from integrations.services.external_connectors import ConnectorOAuthError

    def load_progress_run(model_or_queryset, **lookup):
        run = get_object_or_404(model_or_queryset, **lookup)
        _require_progress_ownership(run)
        return run

    data = _progress_payload(request)
    token = request.headers.get("X-Pulse-Execution-Token")
    if data["transition"] == "heartbeat":
        return Response(record_heartbeat(run_id, token))
    if data["transition"] == "stage_progress":
        run = save_stage_progress(run_id, data, token)
    elif data["transition"] == "draft_saved":
        try:
            run, organization, _, _, _ = _locked_pipeline_run_context(run_id, request=request, load=load_progress_run)
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        validate_execution(run, token, required=True)
        _require_active(run)
        require_month_source_contract(run.run_request or {})
        _advance_saved_draft(run, organization, data["revision_ids"])
    else:
        # Failure reporting also works before source preflight succeeds.
        run = load_progress_run(
            ContentFactoryRun.objects.select_for_update(),
            run_id=run_id,
            workflow="startup_monthly_update",
        )
        validate_execution(run, token, required=True)
        prior_failure = (run.result or {}).get("failure") or {}
        already_recorded = run.status == ContentFactoryRunStatus.BLOCKED and prior_failure.get("code") == PULSE_CHECKPOINT_SIZE_ERROR
        if not already_recorded:
            _require_active(run)
            _record_rejected_checkpoint(run)
    return Response({
        "status": run.status,
        "current_step": run.current_step,
        "updated_at": run.updated_at.isoformat(),
    })


def record_heartbeat(run_id, token):
    """Stamp ``_valley_meta.last_heartbeat_at`` without reading or rewriting the result.

    The result can hold large evidence, so the stamp is a single ``jsonb_set``.
    ``updated_at`` is left alone: a heartbeat is liveness, not progress, and the
    worker's next checkpoint compares against ``updated_at``.
    """
    from django.db import connection
    from django.db.models import Case, Value, When
    from django.db.models.expressions import RawSQL
    from django.db.models.fields.json import KeyTextTransform, KeyTransform
    from django.shortcuts import get_object_or_404

    run = get_object_or_404(
        ContentFactoryRun.objects.select_for_update().only("status", "current_step", "updated_at").annotate(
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
    now = timezone.now().isoformat()
    rows = ContentFactoryRun.objects.filter(pk=run.pk)
    if connection.vendor == "postgresql":
        rows.update(result=RawSQL(
            "jsonb_set(COALESCE(result, '{}'::jsonb), '{_valley_meta}', "
            "COALESCE(result->'_valley_meta', '{}'::jsonb) || jsonb_build_object('last_heartbeat_at', %s::text))",
            (now,),
        ))
    else:
        result = dict(rows.values_list("result", flat=True).get() or {})
        result["_valley_meta"] = {**(result.get("_valley_meta") or {}), "last_heartbeat_at": now}
        rows.update(result=result)
    return {"status": run.status, "current_step": run.current_step, "last_heartbeat_at": now}


def _require_progress_ownership(run):
    if OWNER_RESULT_KEY in (run.result or {}):
        raise RevisionConflict("The backend owns progress for this run.")


def _require_active(run):
    _require_progress_ownership(run)
    if run.status not in {ContentFactoryRunStatus.QUEUED, ContentFactoryRunStatus.RUNNING}:
        raise RevisionConflict("This run is no longer accepting work.")
