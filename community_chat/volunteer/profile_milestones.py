"""Private, bounded Profile activity from member-owned source records."""

import logging
from contextlib import nullcontext
from datetime import datetime, time

from django.db import DatabaseError, connection, transaction
from django.db.models import CharField, Exists, OuterRef, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from crm.models import CrmEvent
from roo.models import Ledger

from . import ladder
from .access import VolunteerError, community_id
from .badges import catalogue, keys, member, reveal
from .badges.checkins import recent_member_checkins
from .credits import COUNTS, NON_LEVEL_ACTIONS, classify, one_record_enabled, recognition_level_microroo
from .display_level import confirmation_rows, level_rounds
from .models import VolunteerMemberState, VolunteerOpeningEntry, VolunteerRecognition
from .point_history import earned_wallet_credits, with_wallet_amount
from .policy import MELBOURNE, roo

logger = logging.getLogger(__name__)
LIMIT = 10
FILTERS = frozenset({"all", "earned", "spent", "levels", "badges", "events"})
PURCHASES = ("POINTS_PURCHASE", "APPLE_IAP", "PLAY_IAP")
NON_EARNED = (*PURCHASES, "ACCOUNT_MERGE", "VOLUNTEER_CORRECTION")
SPEND_TITLES = {
    "COWORKING": "Booked coworking",
    "EVENT_DISCOUNT": "Redeemed an event perk",
    "MEETING_ROOM": "Booked a meeting room",
    "REWARD_REDEMPTION": "Redeemed a reward",
    "ROO_WARDROBE": "Picked a Roo outfit",
}
EARN_TITLES = {
    "FIRST_CHANNEL_POST": "Joined a community conversation",
    "MONTHLY_UPDATE_DRAFT": "Shared a startup update",
    "MENTOR_SESSION": "Completed a mentoring session",
    "MLAI_ARCADE": "Won Roo in the Arcade",
    "BADGE_REVEAL": "Revealed a badge",
    "VOLUNTEER_LEVEL_BONUS": "Received a level bonus",
}
RANK_TITLES = {
    "helpful_answer": "Answered a community question",
    "introduce_yourself": "Introduced yourself",
    "boost_startup": "Engaged with a startup post",
    "monthly_startup_update": "Shared a startup update",
    "attend_first_event": "Attended your first event",
}
ATTENDANCE_ACTION = "attend_first_event"
AWARD_DAY = (
    r"^(?:[0-9]{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12][0-9]|3[01])"
    r"|(?:0[469]|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|1[0-9]|2[0-8]))"
    r"|(?:[0-9]{2}(?:0[48]|[2468][048]|[13579][26])|(?:0[48]|[2468][048]|[13579][26])00)-02-29)$"
)


def _amount(ledger):
    for value in (ledger.delta_microroo, ledger.points_delta_microroo):
        if value is not None:
            return value
    whole = ledger.delta if ledger.delta is not None else ledger.points_delta
    return (whole or 0) * 1_000_000


def _activity(identity, category, title, *, at=None, day=None, amount=None, unit=None, detail=None, destination=None):
    date = at.astimezone(MELBOURNE).date() if at is not None else day
    result = {
        "id": identity,
        "categories": [category],
        "title": title,
        "occurred_at": at.isoformat() if at is not None else None,
        "occurred_on": date.isoformat(),
        "precision": "instant" if at is not None else "day",
    }
    if amount is not None:
        result.update(amount=roo(amount), unit=unit)
    if detail:
        result["detail"] = detail
    if destination:
        result["destination"] = destination
    return result


def _time(value):
    """Parse timestamps written by the owning ceremony, rejecting undated rows."""
    try:
        result = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return result if result is not None and timezone.is_aware(result) else None


def _sort_key(row):
    moment = _time(row["occurred_at"])
    if moment is None:
        moment = datetime.combine(parse_date(row["occurred_on"]), time.min, tzinfo=MELBOURNE)
    source, _, key = row["id"].partition(":")
    return moment, source, key.zfill(20) if key.isdecimal() and source == "ledger" else key


def _recognition_title(record):
    title = RANK_TITLES.get(record.action_key) or record.policy_snapshot.get("title")
    return title[:180] if isinstance(title, str) and title.strip() else "Contribution recognised"


def _destination(recognition):
    return {"type": "contribution", "id": str(recognition.pk)}


def _spend_title(ledger):
    return SPEND_TITLES.get(ledger.reference_type) or SPEND_TITLES.get(ledger.source) or "Spent Roo points"


def _earned_title(ledger):
    return EARN_TITLES.get(ledger.reference_type) or (
        f"Earned Roo · {ledger.get_source_display()}" if ledger.source in dict(Ledger.SOURCE_CHOICES) else "Earned Roo"
    )


def _owned_recognition(ledger, user):
    record = getattr(ledger, "volunteer_recognition", None)
    if record and record.user_id == user.pk and record.community == community_id():
        return record
    return None


def _rank_amount(ledger, recognition, state):
    if state is None or ledger.pk <= state.historical_ledger_cutoff:
        return 0
    if recognition is not None:
        return recognition_level_microroo(recognition) if recognition.status == "approved" else 0
    return ledger.amount if classify(ledger)[0] == COUNTS else 0


def _spends():
    return Q(amount__lt=0) & (Q(kind="SPEND") | Q(kind__isnull=True))


def _refund_destination(ledger):
    original = ledger.refund_of
    if (original is None or original.user_id != ledger.user_id or _amount(original) >= 0
            or original.kind not in (None, "SPEND") or original.reference_type in NON_EARNED):
        return None
    return {
        "type": "wallet_spend",
        "title": _spend_title(original),
        "amount": roo(_amount(original)),
        "occurred_at": original.created_at.isoformat(),
        "occurred_on": original.created_at.astimezone(MELBOURNE).date().isoformat(),
    }


def _wallet_row(ledger, user, state):
    recognition = _owned_recognition(ledger, user)
    amount = ledger.amount
    reference = ledger.reference_type
    unit, category, detail, destination = "roo", "adjustment", None, None
    if ledger.kind == "REFUND":
        category, title, destination = "refund", "Roo refunded", _refund_destination(ledger)
    elif ledger.source == "purchased_topup" or reference in PURCHASES:
        category, title = "purchase", "Bought Roo points"
    elif reference in ("VOLUNTEER_CORRECTION", "ACCOUNT_MERGE") or ledger.kind == "ADJUST":
        title = "Roo balance adjusted"
    elif amount < 0 and ledger.kind in (None, "SPEND"):
        category, title = "spent", _spend_title(ledger)
    elif amount > 0 and ledger.kind in (None, "EARN"):
        category = "earned"
        title = _recognition_title(recognition) if recognition else _earned_title(ledger)
        if recognition:
            destination = _destination(recognition)
        rank_amount = _rank_amount(ledger, recognition, state)
        if rank_amount > 0:
            if rank_amount != amount:
                detail = f"+{roo(amount)} Roo points"
            unit, amount = "contribution", rank_amount
    else:
        title = "Roo balance adjusted"
    row = _activity(
        f"ledger:{ledger.pk}", category, title, at=ledger.created_at, amount=amount, unit=unit,
        detail=detail, destination=destination,
    )
    if (category == "earned" and recognition and recognition.status == "approved"
            and recognition.action_key == ATTENDANCE_ACTION):
        event = recognition.source.get("event_id")
        if event:
            row["_attendance_event"] = event
    return row


def _state(user):
    if not one_record_enabled():
        return None
    state = VolunteerMemberState.objects.filter(community=community_id(), user=user).first()
    if state and (state.historical_microroo is not None or VolunteerOpeningEntry.objects.filter(
        community=community_id(), user=user,
    ).exists()):
        return state
    return None


def _wallet(user, selected, now, state):
    query = Ledger.objects.filter(user=user, created_at__lte=now).select_related(
        "volunteer_recognition", "refund_of",
    )
    if selected == "earned":
        query = earned_wallet_credits(query).exclude(reference_type__in=NON_EARNED)
    else:
        query = with_wallet_amount(query).exclude(amount=0)
        if selected == "spent":
            query = query.filter(_spends()).exclude(source="purchased_topup").exclude(reference_type__in=NON_EARNED)
    return [_wallet_row(ledger, user, state) for ledger in query.order_by("-created_at", "-pk")[:LIMIT]]


def _event_credits(user, now, state, event_ids):
    if not event_ids:
        return []
    ledgers = earned_wallet_credits(Ledger.objects.filter(
        user=user, created_at__lte=now,
        volunteer_recognition__user=user, volunteer_recognition__community=community_id(),
        volunteer_recognition__action_key=ATTENDANCE_ACTION, volunteer_recognition__status="approved",
        volunteer_recognition__source__event_id__in=event_ids,
    ).select_related("volunteer_recognition")).exclude(reference_type__in=NON_EARNED)
    return [_wallet_row(ledger, user, state) for ledger in ledgers.order_by("-created_at", "-pk")[:LIMIT]]


def _contributions(user, selected, now, state):
    if state is None:
        return []
    records = VolunteerRecognition.objects.filter(
        community=community_id(), user=user, status="approved", ledger__isnull=True,
        occurred_at__lte=now,
    ).exclude(action_key__in=NON_LEVEL_ACTIONS).filter(
        Q(level_microroo__gt=0) | Q(level_microroo__isnull=True, reward_microroo__gt=0),
    ).order_by("-occurred_at", "-pk")[:LIMIT]
    result = [
        _activity(
            f"recognition:{r.pk}", "earned", _recognition_title(r), at=r.occurred_at,
            amount=recognition_level_microroo(r), unit="contribution", destination=_destination(r),
        ) for r in records
    ]
    opening = VolunteerOpeningEntry.objects.filter(user=user, community=community_id())
    for entry in opening.filter(occurred_at__lte=now).order_by("-occurred_at", "-pk")[:LIMIT]:
        result.append(_activity(f"opening:{entry.pk}", "earned", "Historical contribution recorded",
                                at=entry.occurred_at, amount=entry.amount_microroo, unit="contribution"))
    if selected == "all":
        for entry in opening.filter(reversed_at__lte=now).order_by("-reversed_at", "-pk")[:LIMIT]:
            result.append(_activity(f"opening-reversal:{entry.pk}", "adjustment", "Contribution corrected",
                                    at=entry.reversed_at, amount=-entry.amount_microroo, unit="contribution"))
    return result


def _levels(user, now, state):
    # The high-water mark knows the baseline, but its write date is not a
    # historical crossing. Use owned level receipts to give crossings dates.
    confirmation = confirmation_rows(user).filter(
        community=community_id(), source_key=f"confirmed-level:{ladder.VERSION}:{user.pk}",
    ).first()
    cap = confirmation.metadata.get("level") if confirmation else None
    if state and state.level_policy == ladder.VERSION and state.level is not None:
        cap = min(cap, state.level) if type(cap) is int else None
    query = level_rounds(user).filter(
        occurred_at__lte=now, source__level__gte=1, source__level__lte=ladder.MAX_LEVEL,
    )
    if type(cap) is int:
        query = query.filter(source__level__lte=cap)
    else:
        query = query.filter(metadata__level_celebration__claimed_at__isnull=False)

    # A claim is itself meaningful activity. Older crossings included in a
    # confirmed baseline use the original receipt date, never today's date.
    rows = []
    # The level policy has a hard ceiling of 200 and one receipt per level.
    # The receipt window remains bounded, even if malformed rows exist.
    for row in query.order_by("-occurred_at", "-pk")[:ladder.MAX_LEVEL]:
        ceremony = row.metadata.get("level_celebration") or {}
        claimed_at = _time(ceremony.get("claimed_at")) if isinstance(ceremony, dict) else None
        if claimed_at is None and type(cap) is not int:
            continue
        at = claimed_at or row.occurred_at
        value = row.source.get("level")
        if at <= now and type(value) is int and 1 <= value <= ladder.MAX_LEVEL:
            rows.append(_activity(f"level:{row.pk}", "levels", f"Reached level {value}", at=at,
                                  detail=ladder.rank_for(value)["name"]))
    return rows


def _badge_awards(user, now, *, complete=False):
    if not member.enabled():
        return []
    entries = catalogue.badge_catalogue()
    names = {badge_id: entry["name"] for badge_id, entry in entries.items()}
    query = member._own_rows(user).filter(
        metadata__badge_id__in=names,
    ).filter(
        Q(metadata__member_visibility__isnull=True) | ~Q(metadata__member_visibility="hidden"),
    ).annotate(
        award_day=Cast(KeyTextTransform("awarded_on", "metadata"), CharField()),
        evidence_ref=Cast(KeyTextTransform("evidence_ref", "metadata"), CharField()),
        awarded_badge=Cast(KeyTextTransform("badge_id", "metadata"), CharField()),
    ).filter(
        award_day__regex=AWARD_DAY,
        award_day__range=("0001-01-01", now.astimezone(MELBOURNE).date().isoformat()),
    )
    if reveal.enabled():
        query = query.exclude(
            Q(created_at__gte=reveal.reveal_from(), metadata__source__isnull=False,
              metadata__source__in=reveal.REVEAL_SOURCES)
            & (Q(metadata__revealed_at__isnull=True) | Q(metadata__revealed_at="") | Q(metadata__revealed_at=None)),
        )
    # Writing the first tier also creates its base grant. A single award
    # should appear once, while distinct awards can share a calendar day.
    matching_tier = query.filter(
        kind=keys.TIER_KIND, awarded_badge=OuterRef("awarded_badge"),
        award_day=OuterRef("award_day"), evidence_ref=OuterRef("evidence_ref"),
    )
    query = query.exclude(Q(kind=keys.GRANT_KIND) & Exists(matching_tier))
    result = []
    # The collection is bounded by the configured base grants and tier grants.
    limit = sum(1 + len(entry["tiers"]) for entry in entries.values()) if complete else LIMIT
    for row in query.order_by("-award_day", "-pk")[:limit]:
        day = _badge_day(row.award_day)
        if day is None:
            continue
        name = names[row.metadata["badge_id"]]
        tier = row.metadata.get("tier") if row.kind == keys.TIER_KIND else None
        result.append(_activity(f"badge:{row.pk}", "badges", f"Earned {name}", day=day,
                                detail=f"Tier {tier}" if type(tier) is int and tier > 0 else None))
    return result


def _badge_day(value):
    try:
        return parse_date(value)
    except ValueError:
        return None


def _events(user, now, *, event_ids=None):
    checkins = recent_member_checkins(user, until=now, limit=LIMIT + 1, event_ids=event_ids)
    names = dict(CrmEvent.objects.filter(luma_event_id__in=[item.event_id for item in checkins])
                 .values_list("luma_event_id", "name"))
    return [
        _activity(
            f"event:{item.event_id}", "events", f"Attended {names[item.event_id]}" if names.get(item.event_id)
            else "Checked in at an MLAI event", at=item.checked_in_at,
        ) for item in checkins
    ]


def _merge_attendance(rows, events):
    """Group a documented same-day first-event credit with its verified check-in."""
    event_by_id = {event["id"]: event for event in events}
    for credit in rows:
        key = credit.pop("_attendance_event", None)
        event = event_by_id.get(f"event:{key}")
        if event is None or credit["occurred_on"] != event["occurred_on"] or "earned" in event["categories"]:
            yield credit
            continue
        event["categories"].append("earned")
        event.update(amount=credit["amount"], unit=credit["unit"], destination=credit["destination"])
        if _sort_key(credit)[0] > _sort_key(event)[0]:
            event["occurred_at"] = credit["occurred_at"]
    yield from events


def profile_milestones(user, selected):
    """Return ten recent entries or the complete visible badge collection."""
    if selected not in FILTERS:
        raise VolunteerError("invalid_filter")
    now = timezone.now()
    unavailable = []

    def read(name, source):
        try:
            with transaction.atomic() if connection.in_atomic_block else nullcontext():
                return source()
        except DatabaseError as exc:
            logger.warning("profile_milestones_source_unavailable source=%s error_type=%s", name, type(exc).__name__)
            unavailable.append(name)
            return []

    state = None
    if selected in {"all", "earned", "levels", "events"}:
        states = read("contribution", lambda: [_state(user)])
        state = states[0] if states else None
    items = []
    if selected in {"all", "earned", "spent"}:
        items.extend(read("wallet", lambda: _wallet(user, selected, now, state)))
    if selected in {"all", "earned"} and "contribution" not in unavailable:
        items.extend(read("contribution", lambda: _contributions(user, selected, now, state)))
    if selected in {"all", "levels"}:
        items.extend(read("levels", lambda: _levels(user, now, state)))
    if selected in {"all", "badges"}:
        items.extend(read("badges", lambda: _badge_awards(user, now, complete=selected == "badges")))
    linked_ids = {item["_attendance_event"] for item in items if "_attendance_event" in item}
    if selected in {"all", "events"} or linked_ids:
        events = read("events", lambda: _events(user, now, event_ids=None if selected in {"all", "events"} else linked_ids))
        missing = linked_ids - {event["id"].removeprefix("event:") for event in events}
        if missing and selected == "all" and "events" not in unavailable:
            events.extend(read("events", lambda: _events(user, now, event_ids=missing)))
        if selected in {"all", "events"} and events and "wallet" not in unavailable:
            event_ids = {event["id"].removeprefix("event:") for event in events}
            known = {item["id"] for item in items}
            items.extend(item for item in read("wallet", lambda: _event_credits(user, now, state, event_ids))
                         if item["id"] not in known)
        items = list(_merge_attendance(items, events))
    matches = (item for item in items if selected == "all" or selected in item["categories"])
    limit = None if selected == "badges" else LIMIT
    return {"items": sorted(matches, key=_sort_key, reverse=True)[:limit], "unavailable_sources": unavailable}
