"""Tell founders when a Pulse draft is ready or needs them, wherever they are.

Before this, the only "ready" signal was raised by the Progress screen itself,
so a founder who left it (as the screen invited) never heard how the draft
ended, and a failure was never announced anywhere.

One row per run, outcome and channel is stored as a ``ContentFactoryCallbackEvent``
lease (no migration), exactly like the article draft-ready outbox
(``content_factory.founder_notification_outbox``), whose transport this reuses:

- ``event_id`` ``pulse-run:{org_id}:{run_id}:{ready|attention}:{dm|email}``
- ``event_type`` ``pulse_run_ready`` or ``pulse_run_attention``
- ``job_id`` the run id

A founder's own agent drafting through ``PulseAgentRequest`` is announced the
same way, with ``pulse-agent:{request_id}:{ready|attention}:{dm|email}``.

A Chat DM from MLAI reaches every signed-in device and raises a phone push
through the relay. Email goes through Resend with a per-row idempotency key.
Everything is off unless ``PULSE_RUN_NOTIFICATIONS_ENABLED`` is true.
"""
from __future__ import annotations

import hashlib
import logging
import time
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from startup_updates.models import PulseAgentRequest
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

logger = logging.getLogger(__name__)

FLAG = "PULSE_RUN_NOTIFICATIONS_ENABLED"
WORKFLOW = "startup_monthly_update"
READY = "ready"
ATTENTION = "attention"
EVENT_TYPES = {READY: "pulse_run_ready", ATTENTION: "pulse_run_attention"}
CHANNELS = ("dm", "email")
# An outcome older than this is never announced (covers a flag switched on later).
ANNOUNCE_WINDOW = timedelta(hours=24)
RETRY_WINDOW = timedelta(hours=23)
CLAIM_LEASE = timedelta(minutes=10)
ENQUEUE_LIMIT = 300
DRAIN_LIMIT = 25
DRAIN_SECONDS = 20
MAX_DM_RECIPIENTS = 8


def enabled() -> bool:
    return bool(getattr(settings, FLAG, False))


def _month_label(run) -> str:
    if isinstance(run, PulseAgentRequest):
        return run.month.strftime("%B")
    from startup_updates.services import get_startup_update_run_target_month
    month = get_startup_update_run_target_month(run)
    return month.strftime("%B") if month else "monthly"


def outcome(run) -> str | None:
    """``ready``, ``attention`` or None while the run is still in hand."""
    if isinstance(run, PulseAgentRequest):
        # A request nobody can answer any more (superseded, account closed) says nothing.
        if run.state == "saved":
            return READY
        return ATTENTION if run.state in {"needs_you", "unreadable", "expired"} and run.reason else None
    from startup_updates.run_queue import automatic_retry
    if run.status == ContentFactoryRunStatus.COMPLETED:
        return READY
    if run.status in {ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.DENIED}:
        # Valley will try again by itself; only announce once it has given up.
        from startup_updates.execution import superseded
        return None if superseded(run) or automatic_retry(run) is not None else ATTENTION
    return None


def copy(run, kind) -> tuple[str, str]:
    """(subject, body) in the same words the apps use. No codes, no dashes."""
    month = _month_label(run)
    if isinstance(run, PulseAgentRequest):
        name = run.agent_name or "Your agent"
        if kind == READY:
            return (f"Your {month} update is ready", run.reason or f"{name} finished drafting it. Review it before you share it.")
        return (f"Your {month} draft needs you", run.reason)
    if kind == READY:
        return (f"Your {month} update is ready",
                "MLAI finished drafting it. Review it before you share it.")
    return (f"Your {month} draft needs attention",
            "MLAI could not finish it. Open Pulse to try again.")


def agent_event_id(request, kind, channel) -> str:
    return f"pulse-agent:{request.pk}:{kind}:{channel}"


def _subject_of(row):
    """The run or agent request a stored notice is about, or None once it is gone."""
    if str(row.event_id).startswith("pulse-agent:"):
        return PulseAgentRequest.objects.select_related("organization").filter(pk=row.job_id).first()
    return ContentFactoryRun.objects.select_related("organization").filter(run_id=row.job_id).first()


def event_id(organization_id, run_id, kind, channel) -> str:
    value = f"pulse-run:{organization_id}:{run_id}:{kind}:{channel}"
    if len(value) < 100:
        return value
    digest = hashlib.sha256(f"{organization_id}:{run_id}".encode()).hexdigest()[:40]
    return f"pulse-run:{digest}:{kind}:{channel}"


def _parse(row) -> tuple[str, str]:
    _, kind, channel = str(row.event_id).rsplit(":", 2)
    return kind, channel


def recipient(run):
    """(user, company) for the founder who started the run, else the startup owner."""
    from django.contrib.auth import get_user_model
    from founder_tools.membership import companies_for_user
    from founder_tools.services import organization_owner_user_id
    from startup_updates.models import UserStartupBinding

    organization = run.organization
    if organization is None:
        return None, None
    candidates = []
    if isinstance(run, PulseAgentRequest):
        # Only the founder who pressed the button; the draft came from their own agent.
        user = get_user_model().objects.filter(pk=run.user_id, is_active=True).first()
        company = companies_for_user(user).filter(pk=run.company_id, organization=organization).first() if user else None
        return (user, company) if company is not None else (None, None)
    binding_id = (run.run_request or {}).get("binding_id")
    if binding_id:
        user_id = UserStartupBinding.objects.filter(pk=binding_id, organization=organization).values_list(
            "user_id", flat=True).first()
        if user_id:
            candidates.append(user_id)
    owner_id = organization_owner_user_id(organization)
    if owner_id:
        candidates.append(owner_id)
    for user_id in dict.fromkeys(candidates):
        user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
        company = companies_for_user(user).filter(organization=organization).first() if user else None
        if company is not None:
            return user, company
    return None, None


def pulse_link(run, company, kind) -> str:
    """A Chat link to the month's Review (ready) or Progress (attention). Ids only."""
    from startup_updates.services import get_startup_update_run_target_month
    origin = str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "https://chat.mlai.au").strip().rstrip("/")
    query = {"company_id": str(company.pk), "view": "review" if kind == READY else "progress"}
    if isinstance(run, PulseAgentRequest):
        # A private agent draft opens where the founder edits it, like the agent's own review link.
        query.update(view="compose", month=run.month.strftime("%Y-%m"))
        if run.saved_update_id and kind == READY:
            query["update_id"] = str(run.saved_update_id)
        return f"{origin}/my-startup/updates?{urlencode(query)}"
    update_id = (run.run_request or {}).get("update_id")
    if update_id and kind == READY:
        query["update_id"] = str(update_id)
    month = get_startup_update_run_target_month(run)
    if month:
        query["month"] = month.strftime("%Y-%m")
    if kind == ATTENTION:
        query["run_id"] = run.run_id
    return f"{origin}/my-startup/updates?{urlencode(query)}"


def enqueue(now=None) -> dict:
    """One row per channel for every Pulse run or agent request that ended in the last day."""
    from content_factory.models import ContentFactoryCallbackEvent
    if not enabled():
        return {"status": "disabled"}
    now = now or timezone.now()
    runs = list(ContentFactoryRun.objects.select_related("organization").filter(
        workflow=WORKFLOW, organization__isnull=False, updated_at__gte=now - ANNOUNCE_WINDOW,
        status__in=[ContentFactoryRunStatus.COMPLETED, ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.DENIED],
    ).order_by("-updated_at")[:ENQUEUE_LIMIT])
    wanted = []
    for run in runs:
        kind = outcome(run)
        if kind is None:
            continue
        wanted.extend((event_id(run.organization_id, run.run_id, kind, channel), run.run_id, kind) for channel in CHANNELS)
    for request in PulseAgentRequest.objects.filter(updated_at__gte=now - ANNOUNCE_WINDOW,
            state__in=["saved", "needs_you", "unreadable", "expired"]).order_by("-updated_at")[:ENQUEUE_LIMIT]:
        kind = outcome(request)
        if kind is not None:
            wanted.extend((agent_event_id(request, kind, channel), request.pk, kind) for channel in CHANNELS)
    existing = set(ContentFactoryCallbackEvent.objects.filter(
        event_id__in=[identifier for identifier, _, _ in wanted]).values_list("event_id", flat=True))
    created = 0
    for identifier, job_id, kind in wanted:
        if identifier in existing:
            continue
        _, was_created = ContentFactoryCallbackEvent.objects.get_or_create(
            event_id=identifier,
            defaults={"job_id": str(job_id)[:100], "event_type": EVENT_TYPES[kind], "emitted_at": now})
        created += int(was_created)
    return {"status": "completed", "created": created}


def _devices(user):
    from content_factory.founder_notification_outbox import _devices as devices
    return devices(user)


def _send(row, run, user, company):
    from agent_runtime import native_crypto
    from content_factory import website_notification_transport as transport
    from content_factory.founder_notification_outbox import post_email
    from system_email.layouts import render_transactional_email
    from uuid import UUID

    kind, channel = _parse(row)
    if outcome(run) != kind:
        return "skipped"  # a later retry changed the outcome; its own row covers it
    subject, body = copy(run, kind)
    link = pulse_link(run, company, kind)
    if channel == "email":
        email = str(getattr(user, "email", "") or "").strip()
        if not email:
            return "skipped"
        from content_factory.founder_notification_outbox import _sender
        payload = {"from": _sender(), "to": [email], "subject": subject, "text": f"{body}\n\n{link}",
                   "html": render_transactional_email(
                       title=subject, paragraphs=(body,),
                       action_label="Review your update" if kind == READY else "Open Pulse", action_url=link)}
        post_email(payload, f"pulse-{kind}/{row.job_id}")
        return "sent"
    devices = _devices(user)
    if not devices or len(devices) > MAX_DM_RECIPIENTS:
        return "skipped"
    notice_id = hashlib.sha256(row.event_id.encode()).hexdigest()
    channel_id = transport.open_dm(devices, notice_id)
    event = native_crypto.sign_event(
        transport.notifier_key(), kind=9, created_at=int(row.created_at.timestamp()),
        tags=[["h", str(UUID(str(channel_id)))], ["mlai-pulse-run", notice_id]] + [["p", key] for key in sorted(devices)],
        content=f"{subject}\n\n{body}\n\n{link}")
    transport.post_event(event)
    return "sent"


def drain(now=None, *, clock=time.monotonic) -> dict:
    """Send each pending row once; transient failures retry with backoff for 23 hours."""
    from content_factory.founder_notification_outbox import retry_delay
    from content_factory.models import ContentFactoryCallbackEvent
    if not enabled():
        return {"status": "disabled"}
    now = now or timezone.now()
    rows = list(ContentFactoryCallbackEvent.objects.filter(
        event_type__in=tuple(EVENT_TYPES.values()), processed_at__isnull=True,
    ).filter(Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - CLAIM_LEASE)).order_by("created_at")[:DRAIN_LIMIT])
    counts = {"sent": 0, "skipped": 0, "retry": 0, "failed": 0}
    deadline = clock() + DRAIN_SECONDS
    for row in rows:
        if clock() >= deadline:
            break
        claimed = ContentFactoryCallbackEvent.objects.filter(pk=row.pk, processed_at__isnull=True).filter(
            Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - CLAIM_LEASE)).update(claimed_at=now)
        if not claimed:
            continue
        try:
            # A lookup error belongs to this notice. A missing run or founder
            # is a terminal skip, never a reason to choose another recipient.
            run = _subject_of(row)
            user, company = recipient(run) if run is not None else (None, None)
            result = _send(row, run, user, company) if user is not None else "skipped"
        except Exception as exc:  # noqa: BLE001 - one row must never stop the sweep
            retryable = getattr(exc, "retryable", True)
            if retryable and row.created_at is not None and now - row.created_at < RETRY_WINDOW:
                ContentFactoryCallbackEvent.objects.filter(pk=row.pk, processed_at__isnull=True).update(
                    claimed_at=now + retry_delay(row, now) - CLAIM_LEASE)
                counts["retry"] += 1
            else:
                ContentFactoryCallbackEvent.objects.filter(pk=row.pk).update(processed_at=now)
                counts["failed"] += 1
            logger.warning("pulse_run_notice_failed run=%s row=%s error=%s", row.job_id, row.event_id,
                           getattr(exc, "outcome", type(exc).__name__))
            continue
        ContentFactoryCallbackEvent.objects.filter(pk=row.pk).update(processed_at=now)
        counts[result] += 1
    return {"status": "completed", **counts}


def scheduled_pulse_sweeps() -> dict:
    """Scheduler entry: release queued months, announce ended runs, score shared updates. Never raises."""
    from community_chat.startups.quality import sweep as score_shared_updates
    from startup_updates.run_queue import promote_held_runs
    results = {}
    for name, function in (("queue", promote_held_runs), ("enqueue", enqueue), ("drain", drain),
            ("quality", score_shared_updates)):
        try:
            results[name] = function()
        except Exception as exc:  # noqa: BLE001
            logger.warning("pulse_sweep_failed sweep=%s error=%s", name, type(exc).__name__, exc_info=True)
            results[name] = {"status": "error"}
    return {"status": "completed", **results}
