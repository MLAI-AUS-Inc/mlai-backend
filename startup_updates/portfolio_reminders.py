"""Preview and dispatch missing-month Pulse emails through the staff outbox."""

from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlencode
from uuid import UUID, uuid5

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.utils import timezone

from crm.models import Contact
from crm.queries import marketing_eligible_q
from founder_tools import portfolio
from founder_tools.membership import companies_for_user
from founder_tools.portfolio_models import PortfolioInteraction, PortfolioReminder
from roo.permissions import is_mlai_admin_user
from system_email import api as email
from system_email.models import SystemEmail, SystemEmailSuppression
from system_email.transport_resend import SystemEmailError
from vibe_raising.registration import company_is_verified

from .models import MonthlyUpdateDraft, MonthlyUpdateReminderDelivery
from .monthly_groups import requested_month

KEY = "startup_portfolio_pulse"
LIMIT = 200
SALT = "staff-portfolio-pulse-preview"
COOLDOWN = timedelta(days=7)


def recipients(ids, month, *, now, omit_batch=None):
    output = []
    for org, company, aliases, classification, _ in portfolio.population()[0]:
        if not org or org.pk not in ids:
            continue
        reason = classification if classification != "open" else ""
        user = company.profile.user if company and company.profile_id else None
        if not reason and (not user or not user.email_verified_at or not user.is_active or (
            len({alias.profile.user_id for alias in aliases if alias.profile_id}) > 1
            and company.membership_policy != company.SHARED_ACCESS
        )):
            reason = "recipient_unresolved"
        if not reason and not companies_for_user(user).filter(pk=company.pk).exists():
            reason = "recipient_no_access"
        if not reason and not company_is_verified(company):
            reason = "registration_required"
        if not reason and MonthlyUpdateDraft.objects.published().filter(organization=org, month=month).exists():
            reason = "published"
        if not reason:
            address = user.email.strip().lower()
            contact = Contact.objects.filter(email=address, marketing_consent=Contact.MarketingConsent.GRANTED)
            if not contact.filter(marketing_eligible_q(now)).exists() or SystemEmailSuppression.objects.filter(
                email=address, cleared_at__isnull=True,
            ).exists():
                reason = "email_unavailable"
        if not reason:
            old = PortfolioReminder.objects.filter(recipient=user).exclude(batch=omit_batch)
            if old.filter(organization=org, month=month).exclude(state__in=("skipped",)).exists():
                reason = "already_requested"
            elif old.filter(sent_at__gte=now - COOLDOWN).exists() or MonthlyUpdateReminderDelivery.objects.filter(
                user=user, dispatched_at__gte=now - COOLDOWN,
            ).exists():
                reason = "recent_reminder"
            elif old.filter(state__in=("sending", "unknown")).exists():
                reason = "delivery_pending"
        output.append((org, company, user, reason))
    return output


def _response(org, user, reason):
    return {
        "organizationId": org.pk, "name": org.name, "reason": reason or None,
        "recipient": user.email if user and not reason else None,
    }


def preview(actor, data, *, mentoring_access=False):
    month = requested_month(data.get("month"))
    if not month or month > portfolio.local_day(timezone.now()).replace(day=1):
        raise ValueError("Choose an existing reporting month")
    ids = data.get("organizationIds")
    filters = data.get("filters")
    now = timezone.now()
    if ids is None and isinstance(filters, dict) and len(filters) <= 16 and all(
        isinstance(value, str) and len(value) <= 200 for value in filters.values()
    ):
        matching = portfolio.filtered(portfolio.load(now=now, mentoring_access=mentoring_access), filters, now=now)
        ids = [row["organizationId"] for row in matching if row["organizationId"] and (
            not filters.get("queue") or any(item["key"] == filters["queue"] for item in row["queues"])
        )]
    if not isinstance(ids, list) or len(ids) > LIMIT or any(type(pk) is not int or pk < 1 for pk in ids):
        raise ValueError("Select up to 200 organisations")
    rows = recipients(set(ids), month, now=now)
    targets = [(org.pk, user.pk) for org, _, user, reason in rows if not reason]
    token = signing.dumps(
        {"actor": actor.pk, "month": month.isoformat(), "targets": targets},
        salt=SALT, compress=True,
    ) if targets else None
    return {
        "token": token, "month": month.strftime("%Y-%m"),
        "subject": f"Your {month:%B %Y} Pulse update",
        "message": "When you have a moment, share your monthly progress in Pulse. You can save a draft and come back to it later.",
        "recipients": len({user_id for _, user_id in targets}),
        "results": [_response(org, user, reason) for org, _, user, reason in rows],
        "canConfirm": settings.STARTUP_PORTFOLIO_REMINDERS_ENABLED and email.routes_to_resend(KEY)
        and actor.has_perm("founder_tools.add_portfolioreminder"),
    }


def confirm(actor, token):
    if not settings.STARTUP_PORTFOLIO_REMINDERS_ENABLED or not email.routes_to_resend(KEY):
        return {"status": "disabled", "batch": None, "results": []}
    signed = signing.loads(token, salt=SALT, max_age=600)
    if signed["actor"] != actor.pk:
        raise ValueError("This preview belongs to another account")
    month = requested_month(signed["month"])
    targets = dict(signed["targets"])
    batch = uuid5(UUID("8d456521-401b-42c3-a361-c0887105b70f"), token)
    with transaction.atomic():
        list(get_user_model().objects.select_for_update().filter(
            pk__in=set(targets.values()),
        ).order_by("pk").values_list("pk", flat=True))
        valid = recipients(set(targets), month, now=timezone.now(), omit_batch=batch)
        for org, _, user, reason in valid:
            if not user or user.pk != targets[org.pk]:
                continue
            PortfolioReminder.objects.get_or_create(
                organization=org, recipient=user, month=month,
                defaults={"requester": actor, "batch": batch, "state": "skipped" if reason else "queued", "reason": reason},
            )
    result = batch_status(actor, batch)
    result["status"] = "queued"
    result["batch"] = str(batch)
    return result


def batch_status(actor, batch):
    rows = PortfolioReminder.objects.filter(batch=batch, requester=actor).select_related("organization")
    return {"results": [
        {"organizationId": row.organization_id, "name": row.organization.name, "state": row.state, "reason": row.reason or None}
        for row in rows.order_by("pk")
    ]}


def _context(groups, month):
    base = settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/")
    startups = []
    for org, company in groups:
        params = {"company_id": company.pk, "month": month.strftime("%Y-%m"), "view": "new"}
        draft = MonthlyUpdateDraft.objects.filter(organization=org, month=month).order_by("-updated_at", "-pk").first()
        if draft:
            params.update(view="review", update_id=draft.pk)
        startups.append({"name": org.name, "url": f"{base}/my-startup/updates?{urlencode(params)}"})
    return {"month": month.strftime("%B %Y"), "startups": startups}


def dispatch_queued(*, now=None):
    """The scheduler sends one message per batch recipient with final eligibility checks."""
    if not settings.STARTUP_PORTFOLIO_REMINDERS_ENABLED or not email.routes_to_resend(KEY):
        return {"status": "disabled"}
    now = now or timezone.now()
    _reconcile_sends(now)
    groups = PortfolioReminder.objects.filter(state="queued").order_by("created_at").values_list(
        "batch", "recipient_id", "month",
    )[:100]
    outcome = defaultdict(int)
    for batch, user_id, month in dict.fromkeys(groups):
        ids, items, recipient = _claim(batch, user_id, month, now)
        if not ids:
            continue
        key = f"{KEY}:{batch}:{user_id}"
        try:
            result = email.send(KEY, to=recipient.email, context=_context(items, month), idempotency_key=key, user_id=user_id)
        except SystemEmailError as exc:
            state = "unknown" if exc.retryable else "failed"
            PortfolioReminder.objects.filter(pk__in=ids).update(state=state, reason=exc.code[:80])
        else:
            state = "sent"
            _record_sent(ids, batch, month, timezone.now(), result.provider_message_id)
        outcome[state] += len(ids)
    return {"status": "completed", **outcome}



@transaction.atomic
def _record_sent(ids, batch, month, sent_at, provider_id):
    reminders = PortfolioReminder.objects.filter(pk__in=ids)
    reminders.update(state="sent", sent_at=sent_at, provider_id=provider_id[:100], reason="")
    for reminder in reminders:
        PortfolioInteraction.objects.get_or_create(
            organization_id=reminder.organization_id,
            key=uuid5(batch, f"pulse:{reminder.pk}"),
            defaults={"actor_id": reminder.requester_id, "kind": "reminder", "channel": "email",
                      "text": f"Pulse reminder for {month:%B %Y}", "occurred_at": sent_at},
        )


def _reconcile_sends(now):
    # A process may exit after the shared sender records provider acceptance.
    inflight = PortfolioReminder.objects.filter(state__in=("sending", "unknown")).order_by("pk")
    for row in inflight[:200]:
        key = f"{KEY}:{row.batch}:{row.recipient_id}"
        receipt = SystemEmail.objects.filter(idempotency_key=key, sent_at__isnull=False).exclude(provider_message_id="").first()
        if receipt:
            _record_sent([row.pk], row.batch, row.month, receipt.sent_at, receipt.provider_message_id)
        elif row.state == "sending" and now - row.created_at >= timedelta(minutes=20):
            PortfolioReminder.objects.filter(pk=row.pk, state="sending").update(state="unknown", reason="awaiting_provider_reconciliation")

def _claim(batch, user_id, month, now):
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user_id)
        rows = list(PortfolioReminder.objects.select_related("requester").filter(
            batch=batch, recipient_id=user_id, month=month, state="queued",
        ).order_by("pk"))
        if not rows:
            return [], [], None
        requester = rows[0].requester
        if not (requester and requester.is_staff and is_mlai_admin_user(requester)
                and requester.has_perm("founder_tools.add_portfolioreminder")):
            PortfolioReminder.objects.filter(pk__in=[row.pk for row in rows]).update(state="skipped", reason="staff_access_revoked")
            return [], [], None
        fresh = {org.pk: (org, company, user, reason) for org, company, user, reason in recipients(
            {row.organization_id for row in rows}, month, now=now, omit_batch=batch,
        )}
        ids, items, recipient = [], [], None
        for row in rows:
            org, company, user, reason = fresh.get(row.organization_id, (None, None, None, "startup_unavailable"))
            if reason or not user or user.pk != user_id:
                row.state, row.reason = "skipped", reason or "recipient_changed"
                row.save(update_fields=["state", "reason"])
            else:
                items.append((org, company))
                ids.append(row.pk)
                recipient = user
        PortfolioReminder.objects.filter(pk__in=ids).update(state="sending")
        return ids, items, recipient
