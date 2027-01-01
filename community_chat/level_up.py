"""Private presentation and pending-play projection for the contribution Profile."""

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Window
from django.http import Http404
from django.utils import timezone

from . import arcade, arcade_passes
from .roo_avatar.policy import CATALOG
from .roo_avatar.services import owned_items_for
from .volunteer.access import community_id, flag
from .volunteer.display_level import confirmed_level, confirmed_with_history, establish, level_rounds
from .volunteer.ladder import level_for, rank_for
from .volunteer.models import VolunteerMemberState
from .volunteer.services import contribution_total, lock_member

ACTION_COPY = {
    "helpful_answer": "A member marked your answer as useful.",
    "introduce_yourself": "You introduced yourself to the community.",
    "boost_startup": "You helped an MLAI startup get noticed.",
}


def _queue(rows):
    first = rows.annotate(queue_count=Window(expression=Count("pk"))).first()
    return (first.queue_count, arcade.round_payload(first)) if first else (0, None)


def _celebration(user, crossings):
    if not crossings:
        return None
    crossed = {row.source["level"] for row in crossings}
    start, end = min(crossed) - 1, max(crossed)
    rank = rank_for(end)
    owned = owned_items_for(user)
    linked = next((row for row in reversed(crossings) if row.status == "ready"), None)
    return {
        "roundIds": [str(row.pk) for row in crossings],
        "fromLevel": start,
        "level": end,
        "rank": rank["name"],
        "newRank": rank["key"] != rank_for(start)["key"],
        "reason": ACTION_COPY.get(crossings[-1].metadata["level_celebration"].get("action")),
        "wardrobe": [
            {"name": item.name, "price": item.price}
            for items in CATALOG.values()
            for item in items
            if item.required_level in crossed and item.id not in owned
        ],
        "nextPlay": arcade.round_payload(linked) if linked else None,
    }


def _pending(rounds, displayed, earned):
    by_level = {
        row.source["level"]: row for row in rounds
        if row.metadata.get("level_celebration") is not None
    }
    crossings = []
    for level in range(displayed + 1, earned + 1):
        if level not in by_level:
            break
        crossings.append(by_level[level])
    return crossings


def _read_total(user):
    """Read the level total without the member row lock once history exists.

    `state_for` takes `SELECT ... FOR UPDATE` on the member row to create the
    opening safely. A Profile read only needs the existing opening, and
    waiting on that lock behind another write held this GET for 1-3 s in
    production (Dec 2026). Only a member with no opening yet takes the lock.
    """
    state = VolunteerMemberState.objects.filter(community=community_id(), user=user).first()
    return contribution_total(user, state)


def summary(user, *, passes=True):
    """Keep exact play and unread-result counts independent of the legacy list cap."""
    rows = arcade.rounds_for(user).order_by("created_at", "id")
    available, next_play = _queue(rows.filter(status="ready"))
    results = rows.filter(status="revealed")
    if not passes:
        results = results.exclude(metadata__prize__in=arcade_passes.PRIZES)
    unread_results, next_result = _queue(results)
    total = _read_total(user) if flag("enabled") else None
    level = level_for(total) if total is not None else None
    crossings = list(level_rounds(user)) if level is not None else []
    display = min(level, confirmed_level(user, level, crossings)) if level is not None else None
    pending = _pending(crossings, display, level) if level is not None else []
    eligible = rows.filter(status="ready").exclude(pk__in=[row.pk for row in pending])
    playable, next_eligible_play = _queue(eligible) if pending else (available, next_play)
    return {
        "relayUrl": settings.COMMUNITY_CHAT_RELAY_URL,
        "level": level,
        "celebration": _celebration(user, [
            row for row in crossings
            if row.source["level"] <= level
            and (receipt := row.metadata.get("level_celebration")) is not None
            and not receipt.get("seen_at")
        ]),
        "earnedLevel": level,
        "displayLevel": display,
        "pendingCelebration": _celebration(user, pending),
        "playable": playable,
        "nextEligiblePlay": next_eligible_play,
        "available": available,
        "unreadResults": unread_results,
        **({"passes": arcade_passes.counts(user)} if passes else {}),
        "nextPlay": next_play,
        "nextResult": next_result,
    }


@transaction.atomic
def acknowledge(user, ids):
    """Record exactly the owned crossings shown, safely alongside a concurrent spin."""
    user = lock_member(user)
    rows = _owned_crossings(user, ids)
    preserve_level_before_legacy_action(user)
    _mark_seen(rows)


def preserve_level_before_legacy_action(user):
    """Freeze the cutover baseline before an older client plays or marks it seen."""
    total = contribution_total(user) if flag("enabled") else None
    if total is not None:
        establish(user, level_for(total), level_rounds(user))


def _owned_crossings(user, ids):
    rows = list(arcade.rounds_for(user).select_for_update().filter(
        pk__in=ids, source__trigger="level",
    ).order_by("pk"))
    if len(rows) != len(set(ids)) or any("level_celebration" not in row.metadata for row in rows):
        raise Http404
    return rows


def _mark_seen(rows):
    now = timezone.now().isoformat()
    for row in rows:
        receipt = row.metadata["level_celebration"]
        if not receipt.get("seen_at"):
            row.metadata["level_celebration"] = {**receipt, "seen_at": now}
            row.save(update_fields=("metadata", "updated_at"))


@transaction.atomic
def claim(user, ids, *, passes=True):
    """Confirm only the contiguous, owned levels in the displayed ceremony."""
    user = lock_member(user)
    rows = _owned_crossings(user, ids)
    remaining = [
        row for row in rows
        if not row.metadata["level_celebration"].get("claimed_at")
    ]
    if not remaining:
        return summary(user, passes=passes)
    total = contribution_total(user) if flag("enabled") else None
    if total is None:
        return None
    earned = level_for(total)
    rounds = level_rounds(user)
    record = establish(user, earned, rounds)
    confirmed = confirmed_with_history(record, earned, rounds)
    selected = sorted(row.source["level"] for row in remaining)
    requested = selected[-1]
    if requested > earned or selected != list(range(confirmed + 1, requested + 1)):
        return None
    now = timezone.now().isoformat()
    for row in remaining:
        ceremony = row.metadata["level_celebration"]
        row.metadata["level_celebration"] = {**ceremony, "seen_at": now, "claimed_at": now}
        row.save(update_fields=("metadata", "updated_at"))
    record.metadata["level"] = requested
    record.save(update_fields=("metadata", "updated_at"))
    return summary(user, passes=passes)
