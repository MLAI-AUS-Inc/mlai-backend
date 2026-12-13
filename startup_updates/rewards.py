"""Startup Pulse credits, keyed to an approved update and a Melbourne month."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import CharField, Exists, OuterRef, Q
from django.db.models.functions import Cast

from organizations.models import Organization
from roo.models import Ledger
from startup_updates.models import MonthlyUpdateDraft
from startup_updates.reward_guard import has_monthly_completion, locked_business, reward_approval
from startup_updates.reward_policy import MONTHLY_POINTS, STANDARD_POINTS

MELBOURNE = ZoneInfo("Australia/Melbourne")


def reward_key(draft, month=None, *, business=None):
    """An edit, retry, different founder or reporting date cannot repay an update."""
    key = f"monthly_update_reward:organization:{draft.organization_id}:update:{draft.pk}"
    if business:
        key += f":business:{business}"
    return f"{key}:month:{month:%Y-%m}" if month is not None else key


def reward_month_bounds(at):
    """Use a fixed Australian calendar regardless of editable reporting settings."""
    local = at.astimezone(MELBOURNE)
    start = datetime(local.year, local.month, 1, tzinfo=MELBOURNE)
    end = datetime(local.year + (local.month == 12), local.month % 12 + 1, 1, tzinfo=MELBOURNE)
    return start, end


def update_ledger(draft):
    """Include historical awards made before credits were keyed per update."""
    return Ledger.objects.filter(
        Q(idempotency_key=reward_key(draft))
        | Q(reference_type="MONTHLY_UPDATE_DRAFT", reference_id=str(draft.pk)),
        source="STARTUP_UPDATE", kind="EARN",
    ).annotate(reversed_credit=Exists(Ledger.objects.filter(
        user_id=OuterRef("user_id"), kind="ADJUST", reference_type="VOLUNTEER_CORRECTION",
        reference_id=Cast(OuterRef("pk"), CharField()), delta_microroo=-OuterRef("delta_microroo"),
    ))).order_by("created_at", "pk").first()


def reward_receipt(ledger, *, user=None, awarded=False):
    """Expose credited points without disclosing another founder's identity."""
    from roo.services import PointsService

    exact = ledger.delta_microroo
    if exact is None:
        # Historical ledger rows can predate the microroo columns. Report their
        # recorded whole-point amount without mutating a wallet during a read.
        whole = ledger.delta if ledger.delta is not None else ledger.points_delta
        exact = PointsService.roo_to_microroo(whole or 0)
    points = PointsService.microroo_to_legacy_whole(exact)
    month = str(ledger.idempotency_key or "").rsplit(":month:", 1)[-1]
    if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month):
        month = ledger.created_at.astimezone(MELBOURNE).strftime("%Y-%m")
    if getattr(ledger, "reversed_credit", False):
        return unavailable(month, "reversed")
    return {
        "points": points,
        "awarded": awarded,
        "status": "awarded" if awarded else "already_awarded",
        "month": month,
        "tier": "verified_monthly" if points >= MONTHLY_POINTS else "standard",
        "creditedToCurrentUser": bool(user is not None and ledger.user_id == user.pk),
    }


def update_reward_receipt(draft, *, user=None):
    """Read the durable credit receipt; reads never mint points or reverify ABR."""
    ledger = update_ledger(draft) if draft.published_at else None
    return reward_receipt(ledger, user=user) if ledger is not None else None


def unavailable(month, reason):
    """Keep successful publication distinct from an actual wallet credit."""
    return {"points": 0, "awarded": False, "status": "unavailable", "month": month,
            "tier": "standard", "creditedToCurrentUser": False, "reason": reason}


@transaction.atomic
def award_completion(user, company, draft, *, newly_approved=False):
    """Credit one qualifying current update per verified business per Melbourne month.

    The organisation lock serializes different drafts and founder accounts. The
    existing unique ledger key survives edits and retries without a migration.
    Call inside the approval transaction so wallet failures roll back approval.
    """
    from roo.services import PointsService
    from startup_updates.reward_eligibility import startup_reward_eligibility
    from startup_updates.benefits import approval_is_shared

    if user is None or company is None or draft is None or not company.organization_id:
        raise ValueError("An owned, approved startup update is required for rewards.")
    Organization.objects.select_for_update().get(pk=company.organization_id)
    draft = MonthlyUpdateDraft.objects.select_for_update().get(pk=draft.pk)
    if draft.organization_id != company.organization_id or not draft.published_at:
        raise ValueError("Only an approved update for this startup can receive points.")
    existing = update_ledger(draft)
    if existing is not None:
        return reward_receipt(existing, user=user)

    # Approval and the receipt share a transaction. The first approval clock
    # is server-owned, even when a verification lookup crosses midnight.
    first_approval = draft.first_published_at or draft.ready_at or draft.published_at
    start, end = reward_month_bounds(first_approval)
    month = start.strftime("%Y-%m")
    if not newly_approved:
        return unavailable(month, "previously_approved")
    if draft.month != start.date():
        return unavailable(month, "reporting_month")
    approval = reward_approval(draft, user)
    if not approval:
        return unavailable(month, "update_content")
    company, business = locked_business(company)
    if not business:
        return unavailable(month, "registration_required")
    if has_monthly_completion(draft, start, end, company, business):
        return unavailable(month, "monthly_limit")
    eligible = approval_is_shared(approval) and startup_reward_eligibility(company).get("eligible") is True
    amount = MONTHLY_POINTS if eligible else STANDARD_POINTS
    key = reward_key(draft, start, business=business)
    if (getattr(settings, "COMMUNITY_CHAT_VOLUNTEER_ENABLED", False)
            and getattr(settings, "COMMUNITY_CHAT_VOLUNTEER_AWARDS_ENABLED", False)):
        from community_chat.volunteer.receipts import award_startup_update
        created = award_startup_update(user, company, start.date(), draft,
            idempotency_key=key, reward_amount=amount, occurred_at=first_approval)
        ledger = update_ledger(draft)
        if ledger is None:
            raise RuntimeError("The update credit did not produce a ledger receipt.")
    else:
        ledger, created = PointsService.award(
            user=user, delta=amount, source="STARTUP_UPDATE",
            description=f"Startup Pulse update completed — {start:%B %Y}",
            created_by_slack_id=getattr(user, "slack_id", "") or "system",
            idempotency_key=key, reference_type="MONTHLY_UPDATE_DRAFT", reference_id=str(draft.pk),
        )
    from community_chat.arcade import earn_pulse_round
    if created:
        earn_pulse_round(user, draft.pk, organization_id=draft.organization_id)
    return reward_receipt(ledger, user=user, awarded=created)
