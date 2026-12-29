"""Recent Pulse runs for one startup, so every app can show every month's state.

``GET runs/`` answers "what is drafting, what is waiting, what finished and
what needs attention" for the month list and the run card, after a reload or
on another device. It reads only the small parts of each run's result.
``POST runs/<id>/acknowledge/`` dismisses an ended run's card everywhere.
"""
from datetime import timedelta

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from startup_updates.run_queue import acknowledge, automatic_retry
from vibe_raising import views as founder
from vibe_raising.pulse_run_reads import read_run_statuses
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

from .views import ChatStartupAccess

MAX_RUNS = 20
DEFAULT_WINDOW = timedelta(days=30)

ENDED = {ContentFactoryRunStatus.COMPLETED, ContentFactoryRunStatus.FAILED,
         ContentFactoryRunStatus.DENIED, ContentFactoryRunStatus.CANCELLED}


def _light_runs(organization, since):
    rows = ContentFactoryRun.objects.filter(
        workflow=founder.STARTUP_UPDATE_WORKFLOW, organization=organization, domain=organization.domain, created_at__gte=since,
    ).order_by("-created_at", "-id")
    recent = read_run_statuses(rows, limit=MAX_RUNS)
    # The archive is capped, but valid work can be older than the cap.
    from django.db.models import Q
    from startup_updates.services import OPEN_RUN_STATUSES
    from startup_updates.ops_recovery import pending_recoveries
    pending = pending_recoveries(ContentFactoryRun.objects.filter(
        workflow=founder.STARTUP_UPDATE_WORKFLOW, organization=organization, domain=organization.domain, status="failed", resume_available=True
    ))
    older = ContentFactoryRun.objects.filter(
        workflow=founder.STARTUP_UPDATE_WORKFLOW, organization=organization, domain=organization.domain,
    ).exclude(pk__in=[row.pk for row in recent]).filter(
        Q(status__in=OPEN_RUN_STATUSES) |
        Q(pk__in=pending.values("pk"))
    ).order_by("-created_at", "-id")
    return recent + [run for run in read_run_statuses(older, limit=None)
                     if run.status != "failed" or automatic_retry(run)]


def phase(run, progress) -> str:
    """One word the apps switch on: queued, waiting, drafting, ready, needs_attention or cancelled."""
    if progress.get("superseded"):
        return "needs_attention"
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
        "superseded": progress.get("superseded", False),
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
                "waitingToStart", "held", "queuePosition", "nextRetryAt", "automaticRetriesLeft",
                "failureKind", "founderCanFix", "queuePausedByRunId", "outcome", "dueBy"):
        summary[key] = progress[key]
    return summary


class RunsView(ChatStartupAccess, APIView):
    passive_session_read = True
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
        runs = _light_runs(organization, since) if organization else []
        return Response({"runs": [run_summary(run, request.user) for run in runs]})


class AcknowledgeRunView(ChatStartupAccess, APIView):
    @transaction.atomic
    def post(self, request, run_id):
        run = get_object_or_404(ContentFactoryRun.objects.select_for_update(), run_id=run_id,
            workflow=founder.STARTUP_UPDATE_WORKFLOW, organization_id=self.company.organization.pk,
            domain=self.company.organization.domain)
        if run.status not in ENDED or automatic_retry(run):
            raise ValidationError({"runId": "Only a finished draft can be dismissed."})
        acknowledge(run, request.user)
        return Response({"runId": run.run_id, "acknowledged": True})
