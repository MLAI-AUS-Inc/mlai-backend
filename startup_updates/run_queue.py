"""Pulse run queue, liveness and self-healing.

A startup drafts one monthly update at a time. A founder catching up on past
months can queue more: each queued month gets its own run straight away, held
(not dispatched) behind the one in progress. When that run ends, the oldest
held run is released and sent to Valley. No migration: the hold is a marker in
``run_request``.

The same module answers "is anyone working on this run?" for the apps. A run
whose worker has gone quiet is sent to Valley again when a founder looks at it,
at most once a minute, so a stall never waits for a scheduled sweep.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

logger = logging.getLogger(__name__)

STARTUP_UPDATE_WORKFLOW = "startup_monthly_update"
HOLD_KEY = "pulse_queue"
# A queued backlog longer than a year of months is never useful.
MAX_HELD_RUNS = 12
# Valley heartbeats every 30 seconds while it holds a run.
STALLED_AFTER = timedelta(minutes=3)
# A run that has not started this long after its last dispatch is resent.
WAITING_REDISPATCH_AFTER = timedelta(seconds=60)
SELF_HEAL_INTERVAL_SECONDS = 60
MAX_AUTOMATIC_RETRIES = 5
ACK_KEY = "_founder_acknowledged"


def _meta(run) -> dict:
    meta = (run.result or {}).get("_valley_meta") if run is not None else None
    return meta if isinstance(meta, dict) else {}


def _aware(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if not timezone.is_naive(value) else None
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = parse_datetime(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed is not None and not timezone.is_naive(parsed) else None


# ---------------------------------------------------------------------------
# Held runs


def is_held(run) -> bool:
    hold = (getattr(run, "run_request", None) or {}).get(HOLD_KEY)
    return isinstance(hold, dict) and hold.get("held") is True


def hold_payload(behind_run_id: str) -> dict:
    return {"held": True, "behind": str(behind_run_id), "queued_at": timezone.now().isoformat()}


def held_runs(organization):
    """Held runs for this startup, oldest first (the order they will run in)."""
    if organization is None:
        return []
    runs = ContentFactoryRun.objects.filter(
        workflow=STARTUP_UPDATE_WORKFLOW, domain=organization.domain, status=ContentFactoryRunStatus.QUEUED,
        run_request__has_key=HOLD_KEY,
    ).order_by("created_at", "id")
    return [run for run in runs if is_held(run)]


def held_run_for_update(organization, update_id):
    return next((run for run in held_runs(organization)
                 if str((run.run_request or {}).get("update_id")) == str(update_id)), None)


def queue_position(run) -> int | None:
    """1 for the next held run to start, 2 for the one after, and so on."""
    if not is_held(run):
        return None
    organization = getattr(run, "organization", None)
    if organization is None:
        return None
    rows = ContentFactoryRun.objects.filter(
        workflow=STARTUP_UPDATE_WORKFLOW, domain=organization.domain,
        status=ContentFactoryRunStatus.QUEUED,
        run_request__pulse_queue__held=True,
    ).order_by("created_at", "id").values_list("pk", flat=True)
    for index, pk in enumerate(rows, start=1):
        if pk == run.pk:
            return index
    return None


def promote_next_held_run(organization):
    """Release the oldest held run when nothing else is drafting. Returns it, or None.

    Runs inside its own transaction and dispatches after commit, so a caller
    may invoke it from any request or sweep. Two concurrent callers cannot
    release two runs: the held row is locked and the open-run check is
    repeated under that lock.
    """
    from startup_updates.services import OPEN_RUN_STATUSES

    if organization is None:
        return None
    with transaction.atomic():
        scope = ContentFactoryRun.objects.filter(workflow=STARTUP_UPDATE_WORKFLOW, domain=organization.domain)
        # Concurrent promoters wait for the same oldest row. Skipping its
        # lock would let a second promoter release a different month.
        candidate = scope.select_for_update().filter(
            status=ContentFactoryRunStatus.QUEUED, run_request__pulse_queue__held=True,
        ).defer("result").order_by("created_at", "id").first()
        if candidate is None:
            return None
        busy = scope.exclude(run_request__has_key=HOLD_KEY)
        if busy.filter(status__in=OPEN_RUN_STATUSES).exists():
            return None
        # Load the same compact pins as the founder view. Obsolete retries
        # must not occupy an execution slot, even outside the history window.
        from vibe_raising.pulse_run_reads import read_run_statuses
        failed = busy.filter(status=ContentFactoryRunStatus.FAILED, resume_available=True,
                             result___valley_meta__dead_letters__isnull=False)
        from startup_updates.ops_recovery import pending_recoveries
        for stopped in read_run_statuses(pending_recoveries(failed), limit=None):
            if automatic_retry(stopped):
                return None
        if _pausing_run_id(busy, since=candidate.created_at) is not None:
            return None
        request = dict(candidate.run_request or {})
        request.pop(HOLD_KEY, None)
        candidate.run_request = request
        candidate.save(update_fields=["run_request", "updated_at"])
        transaction.on_commit(lambda: _dispatch(candidate), robust=True)
    logger.info("pulse_held_run_released org=%s run=%s", organization.pk, candidate.run_id)
    return candidate


def _pausing_run_id(scope, *, since):
    """The run whose stop is holding the queue, if any.

    A run that stopped after the held months were queued, for a cause that is
    not specific to its own month (a tool to reconnect, a service outage, our
    own error), would stop the next month the same way. The queue waits until
    the founder retries that run, it completes, or the founder dismisses it.
    An empty month does not hold the queue: the next month may have content.
    """
    from startup_updates.failure_kinds import STOPPED_STATUSES, kind_from_parts, pauses_queue

    from startup_updates.execution import superseded
    from vibe_raising.pulse_run_reads import read_run_statuses
    stopped = scope.filter(status__in=STOPPED_STATUSES, updated_at__gte=since)
    for run in read_run_statuses(stopped.order_by("-updated_at"), limit=None):
        if acknowledged(run) or superseded(run):
            continue
        if pauses_queue(kind_from_parts(run.status, run.result.get("failure"), run.error)):
            return run.run_id
    return None


def paused_by(run) -> str | None:
    """For a held run, the stopped run that is holding the queue, else None."""
    if run is None or not is_held(run) or not run.domain:
        return None
    scope = ContentFactoryRun.objects.filter(workflow=STARTUP_UPDATE_WORKFLOW, domain=run.domain).exclude(
        run_request__has_key=HOLD_KEY)
    try:
        return _pausing_run_id(scope, since=run.created_at)
    except Exception:  # noqa: BLE001 - a status read never fails because of this hint
        logger.warning("pulse_queue_pause_read_failed run=%s", run.run_id, exc_info=True)
        return None


def _dispatch(run):
    from integrations.services.valley_harness import notify_valley_run_created
    from startup_updates.services import record_valley_dispatch_result

    record_valley_dispatch_result(run, notify_valley_run_created(run.run_id))


def promote_after_run_ended(run) -> None:
    """Call when a Pulse run reaches a terminal state; never raises."""
    if run is None or run.workflow != STARTUP_UPDATE_WORKFLOW:
        return
    try:
        promote_next_held_run(getattr(run, "organization", None))
    except Exception:  # noqa: BLE001 - the sweep retries within a minute
        logger.warning("pulse_held_run_release_failed run=%s", run.run_id, exc_info=True)


def promote_held_runs(now=None) -> dict:
    """Minute sweep: release held runs whose predecessor ended without telling us."""
    from organizations.models import Organization

    domains = set(ContentFactoryRun.objects.filter(
        workflow=STARTUP_UPDATE_WORKFLOW, status=ContentFactoryRunStatus.QUEUED, run_request__has_key=HOLD_KEY,
    ).values_list("domain", flat=True)[:200])
    released = 0
    for organization in Organization.objects.filter(domain__in=domains):
        if promote_next_held_run(organization) is not None:
            released += 1
    return {"status": "completed", "released": released}


# ---------------------------------------------------------------------------
# Liveness


def last_activity_at(run) -> datetime | None:
    """The newest of the worker heartbeat and the run's own last write."""
    heartbeat = _aware(_meta(run).get("last_heartbeat_at"))
    updated = getattr(run, "updated_at", None)
    values = [value for value in (heartbeat, updated) if value is not None]
    return max(values) if values else None


def is_stalled(run, *, now=None) -> bool:
    """A queued or running run nobody has touched for three minutes."""
    if run is None or is_held(run) or run.status not in {ContentFactoryRunStatus.QUEUED, ContentFactoryRunStatus.RUNNING}:
        return False
    activity = last_activity_at(run)
    return activity is not None and activity < (now or timezone.now()) - STALLED_AFTER


def is_waiting_to_start(run) -> bool:
    return bool(run is not None and run.status == ContentFactoryRunStatus.QUEUED and not is_held(run))


def automatic_retry(run) -> dict | None:
    """The next automatic retry Valley has scheduled for a stopped run, if any."""
    if run is None or run.status not in {ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.BLOCKED}:
        return None
    from startup_updates.execution import resume_refusal
    if resume_refusal(run):
        return None
    meta = _meta(run)
    used = int(meta.get("automatic_recovery_count") or 0)
    if used >= MAX_AUTOMATIC_RETRIES or not run.resume_available:
        return None
    for item in meta.get("dead_letters") or []:
        if not isinstance(item, dict) or item.get("resolved") or item.get("retryable", True) is False:
            continue
        if any(code in str(item.get("error", "")) for code in ("context_length_exceeded", "pulse_context_limit")):
            continue
        due = _aware(item.get("next_retry_at"))
        if due is not None:
            return {"nextRetryAt": due.isoformat(), "automaticRetriesLeft": MAX_AUTOMATIC_RETRIES - used}
    return None


def liveness_payload(run, *, now=None) -> dict:
    """Fields every Pulse run payload carries so apps can tell work from a stall."""
    activity = last_activity_at(run) if run is not None else None
    retry = automatic_retry(run)
    return {
        "lastActivityAt": activity.isoformat() if activity else None,
        "stalled": is_stalled(run, now=now),
        "waitingToStart": is_waiting_to_start(run),
        "held": bool(run is not None and is_held(run)),
        "queuePosition": queue_position(run) if run is not None else None,
        # A held month waiting on another month's stop that the founder must deal with first.
        "queuePausedByRunId": paused_by(run),
        "nextRetryAt": retry["nextRetryAt"] if retry else None,
        "automaticRetriesLeft": retry["automaticRetriesLeft"] if retry else 0,
    }


def needs_redispatch(run, *, now=None) -> bool:
    """A stalled run, or a waiting run whose dispatch failed or was never picked up."""
    from content_factory.run_ownership import OWNER_RESULT_KEY

    if run is None or is_held(run) or OWNER_RESULT_KEY in (run.result or {}):
        return False
    now = now or timezone.now()
    if is_stalled(run, now=now):
        return True
    if not is_waiting_to_start(run):
        return False
    meta = _meta(run)
    if meta.get("dispatch_status") == "failed":
        return True
    attempted = _aware(meta.get("last_dispatch_attempt_at")) or run.updated_at
    return attempted is not None and attempted < now - WAITING_REDISPATCH_AFTER


def note_dispatched(run) -> None:
    """Record that this request just sent the run to Valley.

    Status reads in the same request (and for the next minute) then leave the
    run alone instead of dispatching it a second time.
    """
    try:
        cache.add(f"pulse-self-heal:{run.run_id}", "1", timeout=SELF_HEAL_INTERVAL_SECONDS)
    except Exception:  # noqa: BLE001 - a cache outage only costs one extra dispatch
        logger.warning("pulse_run_note_dispatched_failed run=%s", getattr(run, "run_id", ""), exc_info=True)


def self_heal(run, *, now=None, load_run=None) -> bool:
    """Send a stalled or never-started run to Valley again, at most once a minute.

    Safe to repeat: Valley's per-run lease stops two workers running it. Called
    from founder status polls, so it never raises and never blocks on errors.
    """
    try:
        if run is None or run.workflow != STARTUP_UPDATE_WORKFLOW:
            return False
        if run.status in {ContentFactoryRunStatus.COMPLETED, ContentFactoryRunStatus.CANCELLED,
                          ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.DENIED}:
            if run.organization_id and cache.add(f"pulse-promote:{run.organization_id}", "1", timeout=30):
                promote_after_run_ended(run)
            return False
        if not needs_redispatch(run, now=now):
            return False
        if not cache.add(f"pulse-self-heal:{run.run_id}", "1", timeout=SELF_HEAL_INTERVAL_SECONDS):
            return False
        if load_run is not None:
            run = load_run()
            if not needs_redispatch(run, now=now):
                return False
        _dispatch(run)
        logger.info("pulse_run_self_heal_dispatched run=%s status=%s", run.run_id, run.status)
        return True
    except Exception:  # noqa: BLE001 - a poll must never fail because of recovery
        logger.warning("pulse_run_self_heal_failed run=%s", getattr(run, "run_id", ""), exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Founder acknowledgement


def acknowledged(run) -> bool:
    return bool((run.result or {}).get(ACK_KEY)) if run is not None else False


def acknowledge(run, user) -> None:
    """Remember that the founder dismissed this ended run's card, on every device.

    Written with ``QuerySet.update`` so it is not founder activity on the run.
    """
    result = dict(run.result or {})
    result[ACK_KEY] = {"at": timezone.now().isoformat(), "user_id": getattr(user, "pk", None)}
    ContentFactoryRun.objects.filter(pk=run.pk).update(result=result)
    run.result = result
