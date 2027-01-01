"""Member-facing history of posted wallet changes, including legacy entries."""

from datetime import datetime

from django.core import signing
from django.db.models import BigIntegerField, Case, F, Q, Value, When
from django.db.models.functions import Cast, Coalesce
from rest_framework.exceptions import ValidationError

from .coding import MICROROO_PER_ROO, roo_decimal_string
from .models import Ledger


PURCHASE = Q(source="purchased_topup") | Q(reference_type__in=["POINTS_PURCHASE", "APPLE_IAP", "PLAY_IAP"])
TRANSFER = Q(reference_type="ACCOUNT_MERGE")


def with_wallet_amount(queryset):
    """Annotate signed microroo, preserving the exact amount of legacy rows."""
    # Store purchases have a zero legacy delta. Debits and refunds include
    # their store portion in the full signed amount already.
    return queryset.annotate(posted=Coalesce(
        "delta_microroo", "points_delta_microroo",
        Cast(Coalesce("delta", "points_delta", Value(0)), BigIntegerField()) * MICROROO_PER_ROO,
        output_field=BigIntegerField(),
    )).annotate(amount=Case(
        When(posted=0, reference_type__in=("APPLE_IAP", "PLAY_IAP"), then=F("digital_delta_microroo")),
        default=F("posted"),
    ))


# Classify before paging. Top-ups are recorded as EARN, and some manual
# corrections as SPEND. Older entries may have only a signed amount.
def _category():
    return Case(
        When(TRANSFER, then=Value("transfer")),
        When(kind="REFUND", then=Value("refunded")),
        When(PURCHASE, change__gt=0, then=Value("purchased")),
        When(kind="ADJUST", then=Value("adjusted")),
        When(reference_type="MANUAL_ADJUSTMENT", change__lt=0, then=Value("adjusted")),
        When(Q(kind="EARN") | Q(kind__isnull=True), change__gt=0, then=Value("earned")),
        When(Q(kind="SPEND") | Q(kind__isnull=True), change__lt=0, then=Value("spent")),
        default=Value("adjusted"),
    )


# Never render internal descriptions, free-text reasons or reference IDs.
_REFERENCE_TITLES = {
    "ACCOUNT_MERGE": "Account transfer",
    "BADGE_REVEAL": "Badge reveal",
    "BOOST_POST": "Startup post boost",
    "CHAT_THEME_ACCEPTED": "Theme accepted",
    "CHAT_THEME_ADOPTED": "Theme adoption",
    "CONTENT_FACTORY": "Article generation",
    "CONTENT_FACTORY_IMAGE": "Article image regeneration",
    "COWORKING_BOOKING": "Coworking booking",
    "COWORKING_REFUND": "Coworking cancellation",
    "CYBERTEST_AUDIT": "Security check",
    "EVENT_DISCOUNT": "Event discount",
    "FIRST_CHANNEL_POST": "First channel post",
    "KIMI_MODEL_CALL": "Kimi coding",
    "KIMI_PROMPT": "Kimi prompt",
    "MEETING_ROOM_BOOKING": "Meeting room booking",
    "MEETING_ROOM_REFUND": "Meeting room cancellation",
    "MENTOR_SESSION": "Mentoring session",
    "MLAI_ARCADE": "Arcade prize",
    "MONTHLY_UPDATE_DRAFT": "Startup update reward",
    "POINTS_REQUEST": "Approved points request",
    "REWARD_REDEMPTION": "Reward redemption",
    "ROO_WARDROBE": "Roo wardrobe purchase",
    "TASK_ASSIGNMENT": "Volunteer task completed",
    "TASK_SUBMISSION": "Volunteer task completed",
    "VOLUNTEER_CONTRIBUTION": "Volunteer contribution",
    "VOLUNTEER_CORRECTION": "Volunteer points correction",
    "VOLUNTEER_LEVEL_BONUS": "Volunteer level bonus",
}
_SOURCE_TITLES = {
    "STARTUP_UPDATE": "Startup update reward",
    "CONTENT_FACTORY": "Article tools",
    "COWORKING": "Coworking",
    "MEETING_ROOM": "Meeting room",
    "TASK": "Volunteer task",
    "EVENT": "Community event",
    "MERCH": "Merchandise",
    "TOOLS": "Startup tools",
    "DONATION": "Donation",
}
_CATEGORY_TITLES = {
    "earned": "Roo Points reward",
    "spent": "Roo Points used",
    "adjusted": "Points adjustment",
    "refunded": "Points refund",
    "transfer": "Account transfer",
    "purchased": "Roo Points top-up",
}


def _title(entry):
    if entry.reference_type == "CONTENT_FACTORY" and (entry.idempotency_key or "").startswith(
        "content_factory:topic_generation:"
    ):
        return "Topic generation"
    if entry.reference_type in ("APPLE_IAP", "PLAY_IAP"):
        provider = "Apple" if entry.reference_type == "APPLE_IAP" else "Google Play"
        return f"{provider} top-up" if entry.change > 0 else f"{provider} top-up reversal"
    if entry.category == "purchased":
        return _CATEGORY_TITLES["purchased"]
    return (_REFERENCE_TITLES.get(entry.reference_type)
            or _SOURCE_TITLES.get(entry.source)
            or _CATEGORY_TITLES[entry.category])


def _activity_row(entry):
    row = {
        "id": str(entry.pk),
        "occurred_at": entry.created_at.isoformat(),
        "category": entry.category,
        "title": _title(entry),
        "amount_roo": roo_decimal_string(entry.change),
    }
    if entry.digital_delta_microroo:
        row["digital_roo"] = roo_decimal_string(entry.digital_delta_microroo)
    return row


def wallet_activity(user, *, scope="all", cursor=""):
    """Return a bounded page with a continuation tied to this member and filter."""
    if scope not in ("all", "earned", "spent"):
        raise ValidationError({"filter": "Choose all, earned or spent."})

    rows = with_wallet_amount(Ledger.objects.filter(user=user)).exclude(amount=0).annotate(
        change=F("amount"), category=_category(),
    )
    if scope != "all":
        rows = rows.filter(category=scope)

    salt = f"roo.wallet-activity:{user.pk}:{scope}"
    if cursor:
        try:
            if len(cursor) > 256:
                raise ValueError
            timestamp, pk = signing.loads(cursor, salt=salt)
            when = datetime.fromisoformat(timestamp)
        except (signing.BadSignature, ValueError, TypeError):
            raise ValidationError({"cursor": "Invalid activity cursor."}) from None
        rows = rows.filter(Q(created_at__lt=when) | Q(created_at=when, pk__lt=pk))

    limit = 10 if cursor else 5
    page = list(rows.only("created_at", "source", "reference_type", "idempotency_key", "digital_delta_microroo")
                .order_by("-created_at", "-pk")[:limit + 1])
    next_cursor = None
    if len(page) > limit:
        last = page[limit - 1]
        next_cursor = signing.dumps([last.created_at.isoformat(), last.pk], salt=salt)
    return {"results": [_activity_row(row) for row in page[:limit]], "next_cursor": next_cursor}
