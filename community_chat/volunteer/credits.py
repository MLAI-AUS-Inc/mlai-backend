"""Earned Roo Points count once toward level, whether or not a Volunteer
record mirrors the award. Purchases, spends, refunds and transfers never do.

The one-record flag controls reviewed opening entries, recording task, manual
and request credits, alerting on unknown labels and storing the level.
"""

import hashlib
import logging

from django.conf import settings
from django.db.models import Q, Sum
from django.utils import timezone

from roo.wallet_activity import with_wallet_amount

from .access import community_id

logger = logging.getLogger(__name__)

COUNTS = "counts"
NOT_LEVEL = "not_level"
UNKNOWN_KINDS = frozenset(("unknown", "unknown_reference"))

# Ledger reference types and what each one is. Checked before source or
# description, as in the back-fill plan (section 5.5).
REFERENCE_LABELS = {
    "TASK_ASSIGNMENT": (COUNTS, "rate_card_task"),
    "TASK_SUBMISSION": (COUNTS, "rate_card_task"),
    "MANUAL_ADJUSTMENT": (COUNTS, "manual_award"),
    "POINTS_REQUEST": (COUNTS, "points_request"),
    "VOLUNTEER_CONTRIBUTION": (COUNTS, "volunteer_recognition"),
    "FIRST_CHANNEL_POST": (COUNTS, "first_channel_post"),
    "MONTHLY_UPDATE_DRAFT": (COUNTS, "startup_update"),
    "MENTOR_SESSION": (COUNTS, "mentor_payout"),
    "MLAI_ARCADE": (COUNTS, "arcade_prize"),
    "CHAT_THEME_ACCEPTED": (COUNTS, "theme_acceptance"),
    "CHAT_THEME_ADOPTED": (COUNTS, "theme_adoption"),
    "BADGE_REVEAL": (COUNTS, "badge_reveal"),
    "VOLUNTEER_LEVEL_BONUS": (COUNTS, "level_bonus"),
    "VOLUNTEER_CORRECTION": (NOT_LEVEL, "correction"),
    "COWORKING_REFUND": (NOT_LEVEL, "refund"),
    "MEETING_ROOM_REFUND": (NOT_LEVEL, "refund"),
    "ACCOUNT_MERGE": (NOT_LEVEL, "account_merge"),
    "OPENING_BALANCE": (NOT_LEVEL, "opening_balance"),
    "POINTS_PURCHASE": (NOT_LEVEL, "purchase"),
    "PLAY_IAP": (NOT_LEVEL, "purchase"),
    "APPLE_IAP": (NOT_LEVEL, "purchase"),
}

# The same exceptions apply to legacy rows that have only a signed amount.
NON_EARNING_REFERENCES = tuple(key for key, (label, _) in REFERENCE_LABELS.items() if label == NOT_LEVEL)

# Ledger kinds that write their own Volunteer record when they are credited.
RECORDED_KINDS = {
    "rate_card_task": "Rate-card task",
    "manual_award": "Points awarded by an admin",
    "points_request": "Approved points request",
}


def one_record_enabled():
    """Read the step 2 switch; off unless the deployment turns it on."""
    return bool(getattr(settings, "COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED", False))


def earned(queryset):
    """The same positive credits feed both earned history and the ladder."""
    return (
        with_wallet_amount(queryset.filter(Q(kind="EARN") | Q(kind__isnull=True)))
        .exclude(source="purchased_topup")
        .exclude(reference_type__in=NON_EARNING_REFERENCES)
        .filter(amount__gt=0, refund_of__isnull=True)
    )


def ledger_amount(ledger):
    """The row's exact amount in microroo, falling back to the legacy fields."""
    for value in (ledger.delta_microroo, ledger.points_delta_microroo):
        if value is not None:
            return max(0, value)
    whole = ledger.delta if ledger.delta is not None else ledger.points_delta
    return max(0, (whole or 0) * 1_000_000)


def classify(ledger):
    """Return (label, kind) for one earned wallet credit."""
    if ledger.source == "purchased_topup":
        return NOT_LEVEL, "purchase"
    if ledger.reference_type in REFERENCE_LABELS:
        return REFERENCE_LABELS[ledger.reference_type]
    if ledger.reference_type:
        return COUNTS, "unknown_reference"
    if ledger.source == "STARTUP_UPDATE":
        return COUNTS, "startup_update"
    description = (ledger.description or "").strip()
    if description == "link-love":
        return COUNTS, "reaction"
    if description.startswith("First post in channel"):
        return COUNTS, "first_post"
    if description == "Weekly committee points remuneration":
        return COUNTS, "committee_pay"
    return COUNTS, "unknown"


def recognition_level_microroo(record):
    """Points one Volunteer record adds toward level."""
    if record.ledger_id is not None:
        # A mirror must not promote a purchase to an award or discount a paid
        # reward under an older action-specific policy.
        ledger = record.ledger
        if ledger.kind not in (None, "EARN") or ledger.refund_of_id or classify(ledger)[0] != COUNTS:
            return 0
        return ledger_amount(ledger)
    # Preserve approved rank-only recognition without minting any wallet Roo.
    return record.level_microroo if record.level_microroo is not None else record.reward_microroo


def opening_entries(user):
    """Return the member's reviewed historical entries, including reversals."""
    from .models import VolunteerOpeningEntry

    return VolunteerOpeningEntry.objects.filter(community=community_id(), user=user)


def opening_microroo(user, state):
    """The member's opening balance, or None while their history is being checked."""
    entries = opening_entries(user)
    if entries.exists():
        return (
            entries.filter(reversed_at__isnull=True).aggregate(
                value=Sum("amount_microroo")
            )["value"]
            or 0
        )
    return state.historical_microroo


def _later_credits(user, state):
    """Earned rows after the member's cut-off that no Volunteer record holds yet."""
    from roo.models import Ledger

    from .models import VolunteerRecognition

    known = VolunteerRecognition.objects.filter(
        community=community_id(), user=user, ledger__isnull=False
    ).values("ledger_id")
    return earned(
        Ledger.objects.filter(user=user, pk__gt=state.historical_ledger_cutoff)
    ).exclude(pk__in=known)


def unlabelled_credits(user, state):
    """Rows after the cut-off that the label table doesn't cover."""
    return [
        ledger
        for ledger in _later_credits(user, state).order_by("pk")
        if classify(ledger)[1] in UNKNOWN_KINDS
    ]


def rank_activity(user, state, *, with_details=False):
    """Yield each signed change to the level total after the historical opening."""
    from .models import VolunteerRecognition

    cutoff = state.historical_ledger_cutoff
    records = VolunteerRecognition.objects.filter(community=community_id(), user=user).select_related("ledger")
    if with_details:
        records = records.select_related("opportunity")
    else:
        records = records.only("reward_microroo", "level_microroo", "ledger")
    approved = records.filter(status="approved").filter(
        Q(ledger_id__gt=cutoff) | Q(ledger__isnull=True)
    )
    corrections = records.filter(status="reversed", ledger_id__lte=cutoff)
    for record in approved:
        yield "contribution", record, recognition_level_microroo(record)
    for record in corrections:
        yield "correction", record, -recognition_level_microroo(record)
    for ledger in _later_credits(user, state):
        yield "ledger", ledger, ledger.amount


def earned_total(user, state):
    """Return the reconciled level total without changing wallet or ledger data."""
    opening = opening_microroo(user, state) if one_record_enabled() else state.historical_microroo
    if opening is None:
        return None
    return max(0, opening + sum(amount for _, _, amount in rank_activity(user, state)))


def alert_unlabelled_credits(user, state):
    """Record each unlabelled credit once and tell admins, without blanking a level."""
    from .models import VolunteerSourceReceipt

    alerts = 0
    for ledger in unlabelled_credits(user, state):
        _, created = VolunteerSourceReceipt.objects.get_or_create(
            community=community_id(),
            source_key=f"roo_ledger:unlabelled:{ledger.pk}",
            defaults=dict(
                origin="roo_ledger",
                kind="unlabelled_credit",
                actor=user,
                source={"source_id": f"roo-ledger:{ledger.pk}"},
                metadata=dict(
                    ledger_id=ledger.pk,
                    ledger_source=ledger.source,
                    reference_type=ledger.reference_type or "",
                ),
                occurred_at=ledger.created_at,
                status="alert",
            ),
        )
        if created:
            alerts += 1
            logger.error(
                "volunteer_unlabelled_credit ledger_id=%s source=%s reference_type=%s",
                ledger.pk,
                ledger.source,
                ledger.reference_type or "",
            )
    return alerts


def record_wallet_credit(ledger):
    """Give a counted task, manual or request credit its one Volunteer record.

    Call inside the transaction that wrote the ledger row. Does nothing while
    the step 2 flag is off, for credits of other kinds, or when the record
    already exists, so a replayed award never writes twice.
    """
    if not one_record_enabled() or ledger is None or ledger.user_id is None:
        return None
    label, kind = classify(ledger)
    if label != COUNTS or kind not in RECORDED_KINDS:
        return None
    from .models import VolunteerRecognition
    from .policy import roo
    from .services import lock_member, state_for

    user = lock_member(ledger.user)
    existing = VolunteerRecognition.objects.filter(ledger=ledger).first()
    if existing is not None:
        return existing
    state_for(user, before_ledger=ledger)
    amount = ledger_amount(ledger)
    key = hashlib.sha256(f"roo-ledger:{ledger.pk}".encode()).hexdigest()
    record, _ = VolunteerRecognition.objects.get_or_create(
        community=community_id(),
        user=user,
        outcome_key=key,
        defaults=dict(
            action_key=kind,
            source={"source_id": f"roo-ledger:{ledger.pk}"},
            policy_snapshot=dict(
                key=kind,
                title=RECORDED_KINDS[kind],
                cap_group=f"wallet:{kind}",
                period="none",
                cap=0,
                requires_attendance=False,
                verification="roo_ledger",
                reward_roo=roo(amount),
                reward_max_roo=roo(amount),
            ),
            occurred_at=ledger.created_at,
            note=ledger.description or "",
            status="approved",
            reward_microroo=amount,
            ledger=ledger,
            review_history=[
                dict(
                    decision="approve",
                    automatic=True,
                    actor_id=ledger.created_by_slack_id or "",
                    note="Recorded from the Roo wallet credit",
                    at=timezone.now().isoformat(),
                )
            ],
        ),
    )
    return record


def store_level(state, total):
    """Keep the member's v6 level and the highest v6 level reached on their state row.

    A row stored under another policy (the retired seven-level ladder) starts
    its high-water mark again, so v5 and v6 numbers never mix.
    """
    from . import ladder

    if not one_record_enabled() or total is None:
        return
    level = ladder.level_for(total)
    prior = state.highest_level if state.level_policy == ladder.VERSION else None
    highest = max(level, prior or 0)
    if (state.level, state.highest_level, state.level_policy) == (level, highest, ladder.VERSION):
        return
    state.level, state.highest_level, state.level_policy = level, highest, ladder.VERSION
    state.save(update_fields=("level", "highest_level", "level_policy", "updated_at"))
