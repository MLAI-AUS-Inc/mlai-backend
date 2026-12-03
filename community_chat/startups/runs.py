"""Recent Pulse runs for one startup, so every app can show every month's state.

``GET runs/`` answers "what is drafting, what is waiting, what finished and
what needs attention" for the month list and the run card, after a reload or
on another device. It reads only the small parts of each run's result.
``POST runs/<id>/acknowledge/`` dismisses an ended run's card everywhere.
"""
from datetime import timedelta

from django.db.models.fields.json import KeyTransform
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from startup_updates.run_queue import ACK_KEY, acknowledge
from vibe_raising import views as founder
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

from .views import ChatStartupAccess

MAX_RUNS = 20
DEFAULT_WINDOW = timedelta(days=30)

ENDED = {ContentFactoryRunStatus.COMPLETED, ContentFactoryRunStatus.FAILED,
         ContentFactoryRunStatus.DENIED, ContentFactoryRunStatus.CANCELLED}


def _light_runs(organization, since):
    """Runs with ``result`` replaced by the few keys the summary needs."""
    rows = (ContentFactoryRun.objects
            .filter(workflow=founder.STARTUP_UPDATE_WORKFLOW, domain=organization.domain, created_at__gte=since)
            .defer("result")
            .annotate(pulse_meta=KeyTransform("_valley_meta", "result"),
                      pulse_ack=KeyTransform(ACK_KEY, "result"),
                      pulse_review=KeyTransform("review_required", "result"),
                      pulse_failure=KeyTransform("failure", "result"))
            .select_related("organization")
            .order_by("-created_at", "-id")[:MAX_RUNS])
    runs = list(rows)
    for run in runs:
        run.result = {key: value for key, value in (
            ("_valley_meta", run.pulse_meta), (ACK_KEY, run.pulse_ack),
            ("review_required", run.pulse_review), ("failure", run.pulse_failure),
        ) if value is not None}
    return runs


def phase(run, progress) -> str:
    """One word the apps switch on: queued, waiting, drafting, ready, needs_attention or cancelled."""
    if progress["held"]:
        return "queued"
    if run.status == ContentFactoryRunStatus.CANCELLED:
        return "cancelled"
    if run.status == ContentFactoryRunStatus.COMPLETED:
        return "ready"
    if progress["status"] in {ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.DENIED}:
        # A failure Valley will retry by itself is still in hand.
        return "drafting" if progress["nextRetryAt"] else "needs_attention"
    if run.status == ContentFactoryRunStatus.QUEUED:
        return "waiting"
    return "drafting"


def run_summary(run, user) -> dict:
    progress = founder._serialize_run_progress(run, user)
    summary = {
        "runId": run.run_id,
        "updateId": (run.run_request or {}).get("update_id"),
        "targetMonth": progress["targetMonth"],
        "phase": phase(run, progress),
        "status": progress["status"],
        "displayStage": progress["displayStage"],
        "completedSteps": progress["completedSteps"],
        "totalSteps": progress["totalSteps"],
        "createdAt": run.created_at.isoformat() if run.created_at else None,
        "endedAt": run.updated_at.isoformat() if run.status in ENDED and run.updated_at else None,
        "failureMessage": (founder._run_failure_message(run)
                           if progress["status"] in {ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.DENIED}
                           else None),
        "reviewRequired": bool((run.result or {}).get("review_required")),
    }
    for key in ("canRetry", "canStartAgain", "canRestart", "acknowledged", "lastActivityAt", "stalled",
                "waitingToStart", "held", "queuePosition", "nextRetryAt", "automaticRetriesLeft"):
        summary[key] = progress[key]
    return summary


class RunsView(ChatStartupAccess, APIView):
    startup_read_bucket = "poll"

    def get(self, request):
        raw = request.query_params.get("since")
        since = timezone.now() - DEFAULT_WINDOW
        if raw:
            from django.utils.dateparse import parse_datetime
            try:
                parsed = parse_datetime(raw)
            except (TypeError, ValueError):
                parsed = None
            if parsed is None or timezone.is_naive(parsed):
                raise ValidationError({"since": "Use an ISO 8601 time with a timezone."})
            since = max(parsed, timezone.now() - timedelta(days=366))
        organization = self.company.organization
        runs = _light_runs(organization, since)
        from startup_updates.run_queue import self_heal
        # The newest run is the one a founder is waiting on.
        if runs:
            self_heal(runs[0])
        return Response({"runs": [run_summary(run, request.user) for run in runs]})


class AcknowledgeRunView(ChatStartupAccess, APIView):
    def post(self, request, run_id):
        run = get_object_or_404(ContentFactoryRun.objects.only("id", "run_id", "status", "result"), run_id=run_id,
            workflow=founder.STARTUP_UPDATE_WORKFLOW, domain=self.company.organization.domain)
        if run.status not in ENDED:
            raise ValidationError({"runId": "Only a finished draft can be dismissed."})
        acknowledge(run, request.user)
        return Response({"runId": run.run_id, "acknowledged": True})
