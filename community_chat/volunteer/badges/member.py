"""Services behind the member badge endpoints (02 §10.1): unseen, acknowledge, visibility, next.

Every function works on the caller's own rows only. Nothing here grants,
revokes or proposes a badge; it only adds the post-publication keys
``seen_at`` and ``member_visibility`` (never part of a row's identity).

- ``unseen``: grants and tier rows written by the automatic or approval-linked
  paths that the member has not acknowledged, at most ``UNSEEN_LIMIT``, plus one
  catch-up count for unseen backfill grants (one notice, never one per badge).
- ``acknowledge``: sets ``seen_at`` on the named rows, and on every backfill row
  when ``catch_up`` is true.
- ``set_visibility``: ``shown``, ``hidden`` or ``default`` on one held grant.
- ``next_badges``: up to ``NEXT_LIMIT`` automatic badges the member can still
  earn, filtered by audience, with progress for tiered badges where the rule
  can count it.

Gated by ``COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED`` (default off) in the views.
"""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..access import VolunteerError, community_id
from ..models import VolunteerMemberState, VolunteerSourceReceipt
from . import keys
from .catalogue import badge_catalogue, definition, is_inactive, tiers
from .eligibility import ineligible_ids
from .grants import _lock_member

logger = logging.getLogger(__name__)

UNSEEN_LIMIT = 10
NEXT_LIMIT = 6
ACK_KEY_LIMIT = 50
ACK_CATCH_UP_LIMIT = 2000
VISIBILITIES = ("shown", "hidden", "default")
LIVE_SOURCES = ("auto", "approval")
BACKFILL = "backfill"


def enabled():
    """Whether the member badge endpoints answer (``COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED``)."""
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED", False))


def _own_rows(user):
    return VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind__in=(keys.GRANT_KIND, keys.TIER_KIND),
        status=keys.AWARDED, actor_id=user.pk,
    )


def _unseen(user):
    return _own_rows(user).exclude(metadata__has_key="seen_at")


def _unit(entry):
    value = entry.get("unit")
    return list(value) if isinstance(value, list) and len(value) == 2 else None


def _award_day(value):
    return value if isinstance(value, str) and len(value) == 10 else None


def unseen(user):
    """``{"badges": [...], "catch_up": {"count": n} | None}`` for the member's own unseen rows. Two queries.

    With badge reveal on, face-down rows are left out of ``badges`` (naming
    them would spoil the flip) and counted instead: ``face_down`` is every card
    waiting on the profile and ``face_down_new`` the ones not announced yet.
    """
    from .reveal import enabled as reveal_enabled, face_down_count, pending_ids

    hidden = pending_ids(user) if reveal_enabled() else set()
    live = _unseen(user).filter(metadata__source__in=list(LIVE_SOURCES)).exclude(pk__in=hidden)
    rows = list(live.order_by("occurred_at", "pk").values(
        "source_key", "kind", "metadata__badge_id", "metadata__threshold", "metadata__public_reason",
        "metadata__awarded_on",
    )[:UNSEEN_LIMIT])
    badges = []
    for row in rows:
        entry = definition(row["metadata__badge_id"])
        if entry is None:
            continue
        threshold = row["metadata__threshold"] if row["kind"] == keys.TIER_KIND else None
        reason = row["metadata__public_reason"]
        badges.append({
            "key": row["source_key"],
            "id": entry["id"],
            "name": entry["name"],
            "track": entry["track"],
            "reason": reason.strip() if isinstance(reason, str) and reason.strip() else None,
            "tier": threshold if type(threshold) is int and threshold > 0 else None,
            "unit": _unit(entry),
            "awarded_on": _award_day(row["metadata__awarded_on"]),
        })
    catch_up = _unseen(user).filter(kind=keys.GRANT_KIND, metadata__source=BACKFILL).count()
    result = {"badges": badges, "catch_up": {"count": catch_up} if catch_up else None}
    if reveal_enabled():
        # Present only while badge reveal is on: new badges then wait face down
        # on the profile, and the apps show a nudge instead of the dialog.
        result["face_down"] = face_down_count(user)
        result["face_down_new"] = _unseen(user).filter(pk__in=hidden).count()
    return result


def _clean_keys(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > ACK_KEY_LIMIT:
        raise VolunteerError("invalid_keys")
    if not all(isinstance(key, str) and 0 < len(key) <= 200 for key in value):
        raise VolunteerError("invalid_keys")
    return sorted(set(value))


def _mark(rows, field, value):
    """Set one post-publication metadata key on locked ``rows``; returns how many changed."""
    changed = []
    for row in rows:
        metadata = dict(row.metadata) if isinstance(row.metadata, dict) else {}
        if metadata.get(field) == value:
            continue
        metadata[field] = value
        row.metadata = metadata
        row.updated_at = timezone.now()
        changed.append(row)
    if changed:
        VolunteerSourceReceipt.objects.bulk_update(changed, ["metadata", "updated_at"])
    return len(changed)


def acknowledge(user, keys_value, catch_up=False, face_down=False):
    """Set ``seen_at`` on the member's own named rows (and every backfill row with ``catch_up``).

    Keys that are not the caller's own awarded grant or tier rows are ignored.
    Returns ``{"acknowledged": n}``. Locks the member, then the rows, like the
    grant writers.
    """
    wanted = _clean_keys(keys_value)
    if not isinstance(catch_up, bool):
        raise VolunteerError("invalid_catch_up")
    if not isinstance(face_down, bool):
        raise VolunteerError("invalid_face_down")
    if not wanted and not catch_up and not face_down:
        return {"acknowledged": 0}
    now = timezone.now().isoformat()
    with transaction.atomic():
        if _lock_member(user) is None:
            raise VolunteerError("not_authorised", 403)
        count = 0
        if wanted:
            rows = list(_unseen(user).filter(source_key__in=wanted).select_for_update().order_by("pk"))
            count += _mark(rows, "seen_at", now)
        if catch_up:
            rows = list(_unseen(user).filter(metadata__source=BACKFILL).select_for_update()
                        .order_by("pk")[:ACK_CATCH_UP_LIMIT])
            count += _mark(rows, "seen_at", now)
        if face_down:
            from .reveal import enabled as reveal_enabled, pending_ids

            if reveal_enabled():
                rows = list(_unseen(user).filter(pk__in=pending_ids(user)).select_for_update().order_by("pk"))
                count += _mark(rows, "seen_at", now)
    return {"acknowledged": count}


def visible_to_others(badge_id, visibility):
    """Whether other members see a held badge with this ``member_visibility``."""
    entry = definition(badge_id) or {}
    if visibility == "hidden":
        return False
    return not entry.get("private") or visibility == "shown"


def set_visibility(user, badge_id, visibility):
    """Set ``member_visibility`` on the member's own held grant of ``badge_id``.

    Returns ``{"id", "visibility", "hidden"}``, where ``hidden`` means other
    members cannot see it now (a private badge is hidden until shown).
    """
    if visibility not in VISIBILITIES:
        raise VolunteerError("invalid_visibility")
    if not isinstance(badge_id, str) or definition(badge_id) is None:
        raise VolunteerError("not_found", 404)
    with transaction.atomic():
        if _lock_member(user) is None:
            raise VolunteerError("not_authorised", 403)
        row = (_own_rows(user).filter(kind=keys.GRANT_KIND, source_key=keys.grant_key(user.pk, badge_id))
               .select_for_update().first())
        if row is None:
            raise VolunteerError("not_found", 404)
        _mark([row], "member_visibility", visibility)
    return {"id": badge_id, "visibility": visibility, "hidden": not visible_to_others(badge_id, visibility)}


def _audiences(user):
    """The audiences the member belongs to. One bounded query each."""
    from founder_tools.models import StartupMembership, VibeRaisingCompany
    from mentoring.models import MentorProfile

    found = {"everyone"}
    if (VibeRaisingCompany.objects.filter(profile__user_id=user.pk, closed_at__isnull=True).exists()
            or StartupMembership.objects.filter(user_id=user.pk, removed_at__isnull=True,
                                                company__closed_at__isnull=True).exists()):
        found.add("founder")
    if MentorProfile.objects.filter(user_id=user.pk).exists():
        found.add("mentor")
    if VolunteerMemberState.objects.filter(community=community_id(), user_id=user.pk).exists():
        found.add("volunteer")
    return found


def _progress(rule, user, target):
    """``{"current", "target"}`` from the rule's own count, or None when it cannot count."""
    recount = getattr(rule, "recount", None)
    if recount is None:
        return None
    try:
        current = int(recount({user.pk}).get(user.pk, 0))
    except Exception as exc:  # noqa: BLE001 - progress is a nicety, never a failure
        logger.warning("badge_next_progress_unavailable rule=%s error_type=%s", rule.id, type(exc).__name__)
        return None
    return {"current": max(0, min(current, target)), "target": target}


def next_badges(user):
    """``{"badges": [...]}``: up to ``NEXT_LIMIT`` automatic badges the member can still earn.

    Held tiered badges with a next tier come first (the member is part way),
    then badges not held yet, each in catalogue order. Founder badges only for
    people with a startup, mentor badges only for mentors, volunteer badges
    only for members in the volunteer programme. Members who cannot earn
    automatic badges (1.4) get an empty list.
    """
    from .rules import REGISTRY

    if ineligible_ids([user.pk], staff_ok=False).get(user.pk) is not None:
        return {"badges": []}
    held = set()
    top_tier = {}
    for kind, badge_id, threshold in _own_rows(user).values_list(
        "kind", "metadata__badge_id", "metadata__threshold",
    )[:2000]:
        if kind == keys.GRANT_KIND:
            held.add(badge_id)
        elif type(threshold) is int and threshold > top_tier.get(badge_id, 0):
            top_tier[badge_id] = threshold
    audiences = _audiences(user)
    part_way, fresh = [], []
    for badge_id, entry in badge_catalogue().items():
        if entry["mode"] != "auto" or is_inactive(badge_id) or entry["audience"] not in audiences:
            continue
        values = tiers(badge_id)
        if badge_id in held or badge_id in top_tier:
            following = [value for value in values if value > top_tier.get(badge_id, 0)]
            if values and following:
                part_way.append((badge_id, entry, following[0]))
            continue
        fresh.append((badge_id, entry, values[0] if values else None))
    result = []
    for badge_id, entry, target in (part_way + fresh)[:NEXT_LIMIT]:
        result.append({
            "id": badge_id,
            "name": entry["name"],
            "track": entry["track"],
            "criterion": entry["criterion"],
            "tier": target,
            "unit": _unit(entry),
            "progress": _progress(REGISTRY[entry["rule"]], user, target) if target is not None else None,
        })
    return {"badges": result}
