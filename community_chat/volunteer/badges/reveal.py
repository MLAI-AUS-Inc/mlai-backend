"""Badge reveal: new badges arrive face down and the member flips them on their profile.

A grant or tier row is *face down* when the reveal switch is on, it was written
by the automatic or approval-linked path at or after
``COMMUNITY_CHAT_BADGE_REVEAL_FROM``, and it has no ``revealed_at``. Everything
older (the reviewed import, the backfill, grants from before the switch-on)
stays face up and never pays.

Flipping (``reveal``) sets ``revealed_at`` and, with the points switch on, pays
the catalogue band in Roo once per row (``catalogue.reveal_roo``). The ledger
row uses ``reference_type="BADGE_REVEAL"``, which ``credits.py`` labels as
never counting toward level, and the row's ``source_key`` as its idempotency
key, so a double tap, a second device or a revoke and re-award cannot pay twice.

A tiered badge is flipped one tier at a time. Its base grant is not a card of
its own once a tier row exists: it turns over with the first tier.

Other members only see a badge once it is face up (``profile_progression``).
"""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from roo.services import PointsService

from ..access import VolunteerError, community_id
from ..models import VolunteerSourceReceipt
from ..policy import roo
from . import keys, member
from .catalogue import badge_catalogue, definition, is_inactive, reveal_roo, tier_level, tiers
from .eligibility import ineligible_ids
from .grants import _lock_member

logger = logging.getLogger(__name__)

REVEAL_SOURCES = ("auto", "approval")
REVEAL_KEY_LIMIT = 50
TO_EARN_PROGRESS_LIMIT = 12
LEDGER_REFERENCE = "BADGE_REVEAL"


def reveal_from():
    """The switch-on time as an aware datetime, or None when unset or malformed."""
    raw = getattr(settings, "COMMUNITY_CHAT_BADGE_REVEAL_FROM", "") or ""
    value = parse_datetime(raw.strip()) if isinstance(raw, str) and raw.strip() else None
    if value is None or timezone.is_naive(value):
        return None
    return value


def enabled():
    """Whether new badges arrive face down (member API, reveal switch and a valid start time)."""
    return (
        member.enabled()
        and bool(getattr(settings, "COMMUNITY_CHAT_BADGE_REVEAL_ENABLED", False))
        and reveal_from() is not None
    )


def points_enabled():
    """Whether a first flip pays Roo (``COMMUNITY_CHAT_BADGE_REVEAL_POINTS_ENABLED``)."""
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGE_REVEAL_POINTS_ENABLED", False))


def is_pending(row, start=None):
    """Whether one grant or tier receipt is still face down. No query."""
    start = start or (reveal_from() if enabled() else None)
    if start is None or row.status != keys.AWARDED or row.kind not in (keys.GRANT_KIND, keys.TIER_KIND):
        return False
    metadata = row.metadata if isinstance(row.metadata, dict) else {}
    created = getattr(row, "created_at", None)
    return (
        metadata.get("source") in REVEAL_SOURCES
        and created is not None and created >= start
        and not metadata.get("revealed_at")
    )


def _pending(user):
    start = reveal_from()
    return member._own_rows(user).filter(
        created_at__gte=start, metadata__source__in=list(REVEAL_SOURCES),
    ).exclude(metadata__has_key="revealed_at")


def _cards(rows, tier_badges):
    """The face-down cards among ``rows``: tier rows, and grants with no tier row."""
    cards = []
    for row in rows:
        badge_id = row.metadata.get("badge_id")
        if definition(badge_id) is None:
            continue
        if row.kind == keys.GRANT_KIND and badge_id in tier_badges:
            continue
        cards.append(row)
    return cards


def _tier_badges(user):
    """Badge ids with at least one awarded tier row for the member."""
    return set(member._own_rows(user).filter(kind=keys.TIER_KIND).values_list("metadata__badge_id", flat=True))


def pending_ids(user):
    """Row ids of the member's face-down grant and tier rows (bounded)."""
    return set(_pending(user).values_list("pk", flat=True)[:500])


def face_down_count(user):
    """How many cards the member has to flip (0 while the switch is off)."""
    if not enabled():
        return 0
    rows = list(_pending(user).only("kind", "metadata")[:500])
    return len(_cards(rows, _tier_badges(user)))


def _level(row):
    """1-based tier of a tier row (from ``tier``, else from its threshold), or None."""
    if row.kind != keys.TIER_KIND:
        return None
    level = row.metadata.get("tier")
    if type(level) is int and level > 0:
        return level
    return tier_level(row.metadata.get("badge_id"), row.metadata.get("threshold"))


def _card_payload(row):
    entry = definition(row.metadata["badge_id"])
    return {"key": str(row.pk), "track": entry["track"], "tier": _level(row)}


def _to_earn(user):
    """Every badge the member could still earn, with progress for the first few automatic ones."""
    from .rules import REGISTRY

    if ineligible_ids([user.pk], staff_ok=False).get(user.pk) is not None:
        return []
    held, top_tier = set(), {}
    for kind, badge_id, threshold in member._own_rows(user).values_list(
        "kind", "metadata__badge_id", "metadata__threshold",
    )[:2000]:
        if kind == keys.GRANT_KIND:
            held.add(badge_id)
        elif type(threshold) is int and threshold > top_tier.get(badge_id, 0):
            top_tier[badge_id] = threshold
    audiences = member._audiences(user)
    result, counted = [], 0
    for badge_id, entry in badge_catalogue().items():
        if entry["audience"] not in audiences or is_inactive(badge_id):
            continue
        values = tiers(badge_id)
        target = values[0] if values else None
        if badge_id in held or badge_id in top_tier:
            following = [value for value in values if value > top_tier.get(badge_id, 0)]
            if not following:
                continue
            target = following[0]
        progress = None
        if entry["mode"] == "auto" and target is not None and counted < TO_EARN_PROGRESS_LIMIT:
            counted += 1
            progress = member._progress(REGISTRY[entry["rule"]], user, target)
        result.append({
            "id": badge_id,
            "name": entry["name"],
            "track": entry["track"],
            "criterion": entry["criterion"],
            "mode": entry["mode"],
            "tier": target,
            "unit": member._unit(entry),
            "progress": progress,
            "held": badge_id in held,
        })
    return result


def board(user):
    """The member's own reveal board: face-down cards and everything still to earn.

    Face-down cards carry only an opaque key (the row id, never the receipt key,
    which names the badge), the track and the tier number, so
    the badge itself stays a surprise until the flip. Face-up badges come from
    the profile as before.
    """
    if not enabled():
        raise VolunteerError("badge_reveal_disabled", 404)
    rows = list(_pending(user).order_by("created_at", "pk")[:500])
    cards = _cards(rows, _tier_badges(user))
    to_earn = _to_earn(user)
    return {
        "face_down": [_card_payload(row) for row in cards],
        "to_earn": to_earn,
        "counts": {"face_down": len(cards), "to_earn": len(to_earn)},
        "points": points_enabled(),
    }


def _clean_keys(value, reveal_all):
    if not isinstance(reveal_all, bool):
        raise VolunteerError("invalid_all")
    if reveal_all:
        return None
    if not isinstance(value, list) or not value or len(value) > REVEAL_KEY_LIMIT:
        raise VolunteerError("invalid_keys")
    if not all(isinstance(key, str) and 0 < len(key) <= 200 for key in value):
        raise VolunteerError("invalid_keys")
    return sorted(set(value))


def _amount(row, base_paid):
    badge_id = row.metadata["badge_id"]
    level = _level(row) if row.kind == keys.TIER_KIND else None
    if level == 1 and base_paid.get(badge_id):
        return 0
    return reveal_roo(badge_id, level)


def _mark(row, now, amount, ledger_id):
    metadata = dict(row.metadata)
    metadata.setdefault("seen_at", now)
    metadata.update(revealed_at=now, reveal_roo=amount)
    if ledger_id is not None:
        metadata["reveal_ledger_id"] = ledger_id
    row.metadata = metadata
    row.save(update_fields=["metadata", "updated_at"])


def _pay(user, row, amount, name):
    from ..services import state_for

    # Establish a fresh member's opening before this wallet-only credit (as the Arcade does).
    state_for(user)
    ledger, _ = PointsService.award(
        user=user, delta=amount, source="EVENT", description=f"Badge revealed: {name}"[:255],
        created_by_slack_id="mlai-badges", idempotency_key=f"badge:reveal:{row.source_key}",
        reference_type=LEDGER_REFERENCE, reference_id=str(row.pk),
    )
    return ledger.pk


def reveal(user, keys_value=None, reveal_all=False):
    """Flip the member's own face-down cards named by ``keys_value`` (card keys from the board) or all of them.

    Returns ``{"revealed": [...], "roo": n, "wallet_balance": "..."}``. Keys that
    are not the caller's own face-down cards are ignored, so a repeated request
    returns an empty list and pays nothing.
    """
    if not enabled():
        raise VolunteerError("badge_reveal_disabled", 404)
    wanted = _clean_keys(keys_value, reveal_all)
    pay = points_enabled()
    revealed, total = [], 0
    now = timezone.now().isoformat()
    with transaction.atomic():
        locked = _lock_member(user)
        if locked is None:
            raise VolunteerError("not_authorised", 403)
        rows = list(_pending(locked).select_for_update().order_by("created_at", "pk")[:500])
        tier_badges = _tier_badges(locked)
        bases = {row.metadata.get("badge_id"): row for row in rows
                 if row.kind == keys.GRANT_KIND and row.metadata.get("badge_id") in tier_badges}
        base_paid = {
            badge_id: bool(reward) for badge_id, reward in member._own_rows(locked).filter(
                kind=keys.GRANT_KIND, metadata__has_key="reveal_roo",
            ).values_list("metadata__badge_id", "metadata__reveal_roo")
        }
        for row in _cards(rows, tier_badges):
            if wanted is not None and str(row.pk) not in wanted:
                continue
            badge_id = row.metadata["badge_id"]
            entry = definition(badge_id)
            amount = _amount(row, base_paid) if pay else 0
            ledger_id = _pay(locked, row, amount, entry["name"]) if amount > 0 else None
            _mark(row, now, amount, ledger_id)
            if row.kind == keys.GRANT_KIND:
                base_paid[badge_id] = amount > 0
            base = bases.pop(badge_id, None)
            if base is not None:
                _mark(base, now, 0, None)
            total += amount
            reason = row.metadata.get("public_reason")
            revealed.append({
                "key": str(row.pk),
                "id": badge_id,
                "name": entry["name"],
                "track": entry["track"],
                "criterion": entry["criterion"],
                "reason": reason.strip() if isinstance(reason, str) and reason.strip() else None,
                "tier": row.metadata.get("threshold") if row.kind == keys.TIER_KIND else None,
                "unit": member._unit(entry),
                "awarded_on": member._award_day(row.metadata.get("awarded_on")),
                "roo": amount,
            })
    if revealed:
        logger.info("badge_reveal user=%s cards=%s roo=%s", user.pk, len(revealed), total)
    return {
        "revealed": revealed,
        "roo": total,
        "wallet_balance": roo(PointsService.get_available_microroo(user)),
    }
