"""Follow a "Draft with <agent>" request until its draft is saved.

The founder presses one button and may close the page. ``chat_reply.send``
records one ``PulseAgentRequest`` per press; the scheduler stage ``dispatch``
reads the agent's private reply and saves it through the same checks as the
open page (``chat_reply.follow``). Whichever gets there first saves: the
request id is the save's requestId, so a second save replays the first.

Each check claims one request by lease and commits before it talks to the
agent's transport, so no row lock is held across a network call. The room, the
owner and the exact connection the founder pressed the button for are checked
again every time. No device is present, so only the founder's own recorded
press authorises the read, and only until the deadline.

The financial chart is collected while the agent writes and attached in the
same revision (``chart_for``). A chart that is late, failed or out of date is
left out; it never holds back or changes the writing.
"""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from startup_updates.mcp.draft_task import OWN_APPS
from startup_updates.models import PulseAgentRequest

logger = logging.getLogger(__name__)

LEASE = timedelta(seconds=90)
# Muse and Claude Duet answer when the founder next opens them, and their inbox
# keeps a message for a day. The other agents start as soon as they are asked.
WAIT = timedelta(hours=6)
INBOX_WAIT = timedelta(hours=24)
INBOX_APPS = frozenset({"meta-muse", "claude-duet"})
# How long an ended request still shows on the Pulse page after a reload.
SHOW_ENDED = timedelta(hours=24)


def wait_for(app_id):
    return INBOX_WAIT if app_id in INBOX_APPS else WAIT


def _next_check(row, now):
    """Often while an answer is likely, then less and less."""
    age = now - row.created_at
    if age < timedelta(minutes=15):
        return now + timedelta(seconds=15)
    return now + (timedelta(minutes=1) if age < timedelta(hours=1) else timedelta(minutes=5))


# Recording ------------------------------------------------------------------------

def record(*, request_id, user, company, installation, app_id, channel_id, binding_revision, event_id, scope, month,
        update_id, revision_id):
    """Store one press. A repeated send of the same press keeps the first row."""
    now = timezone.now()
    row, created = PulseAgentRequest.objects.get_or_create(id=UUID(str(request_id)), defaults={
        "user": user, "organization": company.organization, "company_id": company.pk, "installation": installation,
        "agent_name": (installation.name or "")[:120], "app_id": app_id, "channel_id": str(channel_id),
        "binding_revision": binding_revision, "event_id": event_id, "scope": scope, "month": month,
        "base_update_id": update_id, "base_revision_id": revision_id,
        "next_check_at": now + timedelta(seconds=15), "deadline_at": now + wait_for(app_id)})
    if created:
        # Asking again replaces the earlier request, so one month never ends with two answers.
        PulseAgentRequest.objects.filter(user=user, company_id=company.pk, month=month,
            state__in=PulseAgentRequest.OPEN_STATES).exclude(pk=row.pk).update(
                state="superseded", lease_token=None, lease_expires_at=None, updated_at=now)
        if scope == OWN_APPS:
            _start_chart(row, user, company)
    return row


def note(request_id, result):
    """Keep the row in step with what a check found, for the reload and the message."""
    ended = result["state"] in {"saved", "unreadable"}
    fields = {"state": result["state"], "code": result["code"] or "", "reason": (result["reason"] or "")[:300],
        "saved_update_id": result["updateId"], "updated_at": timezone.now()}
    if ended:
        fields.update(lease_token=None, lease_expires_at=None)
    # A saved request stays saved: a slower second reader never reopens it.
    PulseAgentRequest.objects.filter(pk=request_id).exclude(state="saved").exclude(
        state=fields["state"], code=fields["code"]).update(**fields)


def latest(*, user, company, month):
    """The founder's newest request for this month, while there is something to show."""
    now = timezone.now()
    return (PulseAgentRequest.objects.filter(user=user, company_id=company.pk, month=month)
        .exclude(state="superseded")
        .filter(Q(state__in=PulseAgentRequest.OPEN_STATES, deadline_at__gt=now) | Q(updated_at__gt=now - SHOW_ENDED))
        .order_by("-created_at").first())


def own_apps_request(request_id, user):
    """The own-apps press this save answers, or None for any other save."""
    return PulseAgentRequest.objects.filter(pk=request_id, user=user, scope=OWN_APPS).first()


# The financial chart -----------------------------------------------------------------

def _start_chart(row, user, company):
    from integrations.models import ExternalServiceConnection
    from startup_updates.financial_refresh import start_refresh
    try:
        with transaction.atomic():
            sources = sorted(set(ExternalServiceConnection.objects.filter(organization_id=company.organization_id, user=user,
                provider__in=("stripe", "xero")).exclude(status="disconnected").values_list("provider", flat=True)))
            if not sources:
                return
            data = {"requestId": str(row.pk), "targetMonth": row.month.isoformat(), "inputSources": sources}
            if row.base_update_id:
                data.update(updateId=row.base_update_id, expectedRevision=row.base_revision_id)
            else:
                data["creationKey"] = str(row.pk)
            refresh = start_refresh(company=company, user=user, data=data)
    except Exception as exc:  # The chart is an extra; the agent has already been asked.
        logger.warning("pulse_agent_chart_not_started request=%s error=%s", row.pk, type(exc).__name__)
        return
    row.financial_refresh_id = refresh["refreshId"]
    PulseAgentRequest.objects.filter(pk=row.pk).update(financial_refresh_id=row.financial_refresh_id)


def chart_for(row, *, company, user, draft, memo):
    """(selection, evidence) for this save's chart, or (None, None) to leave the chart as it is."""
    from startup_updates.financial_refresh import candidate_for_save
    from startup_updates.revisions import RevisionConflict
    prior = memo.get("financial_history")
    if not row.financial_refresh_id or (isinstance(prior, dict) and not prior.get("enabled")):
        return None, None  # The founder left the chart out of this update.
    try:
        evidence = candidate_for_save(row.financial_refresh_id, company=company, user=user, draft=draft,
            expected_revision=draft.current_revision_id)
    except (RevisionConflict, NotFound, Http404, ValidationError):
        return None, None
    return {"enabled": True, "shareAmounts": bool(isinstance(prior, dict) and prior.get("shareAmounts"))}, evidence


# The scheduler stage --------------------------------------------------------------------

def dispatch(*, limit=5, budget_seconds=20):
    """Check the requests that are due. Returns how many were checked."""
    from startup_updates.mcp import chat_reply
    if not chat_reply.enabled():
        return 0
    started, checked = time.monotonic(), 0
    while checked < limit and time.monotonic() - started < budget_seconds:
        row = claim()
        if row is None:
            break
        checked += 1
        try:
            advance(row)
        except Exception as exc:  # One request must never stop the others.
            logger.warning("pulse_agent_request_retry request=%s error=%s", row.pk, type(exc).__name__)
            _again(row)
    return checked


def claim():
    now = timezone.now()
    with transaction.atomic():
        row = (PulseAgentRequest.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(state__in=PulseAgentRequest.OPEN_STATES, next_check_at__lte=now)
            .filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lt=now))
            .order_by("next_check_at", "pk").first())
        if row is None:
            return None
        row.lease_token, row.lease_expires_at = uuid4(), now + LEASE
        PulseAgentRequest.objects.filter(pk=row.pk).update(lease_token=row.lease_token, lease_expires_at=row.lease_expires_at)
    return row


def _release(row, **fields):
    now = timezone.now()
    PulseAgentRequest.objects.filter(pk=row.pk, lease_token=row.lease_token).update(
        lease_token=None, lease_expires_at=None, next_check_at=_next_check(row, now), **fields)


def _end(row, state, code, reason):
    PulseAgentRequest.objects.filter(pk=row.pk, lease_token=row.lease_token).update(state=state, code=code, reason=reason,
        lease_token=None, lease_expires_at=None, updated_at=timezone.now())


def _again(row):
    """Look again later, or stop once the deadline has passed. The check that just ran was the last one."""
    if timezone.now() < row.deadline_at:
        return _release(row)
    name = row.agent_name or "Your agent"
    _end(row, "expired", "no_reply", f"{name} didn't finish in time. Ask again when you're ready.")


def advance(row):
    from agent_runtime import dot_matrix
    from startup_updates.financial_refresh import submit_refresh
    from startup_updates.mcp import chat_reply, oauth
    name = row.agent_name or "Your agent"
    user = row.user
    if not user.is_active:
        return _end(row, "expired", "account", "")
    try:
        company = oauth.company_for(user, row.company_id)
    except (APIException, oauth.AccessProblem):
        return _end(row, "expired", "startup_unavailable", "")
    if row.financial_refresh_id:
        submit_refresh(row.financial_refresh_id)  # Wakes a chart read that a restart interrupted.
    try:
        chat_reply.follow(user=user, company=company, ticket=chat_reply.ticket_for(row),
            room=lambda: chat_reply.recorded_room(row))
    except dot_matrix.BindingChanged:
        return _end(row, "unreadable", "connection_changed",
            f"Your connection to {name} changed after you asked. Ask again to use the new one.")
    except (NotFound, PermissionDenied) as exc:
        logger.info("pulse_agent_request_disconnected request=%s error=%s", row.pk, type(exc).__name__)
        note(row.pk, chat_reply.outcome("needs_you", "disconnected",
            f"MLAI can't reach your chat with {name}. Check the connection in Apps & agents."))
    _again(row)
