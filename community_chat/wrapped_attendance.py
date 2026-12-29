"""Resolve the maker's event labels against checked-in MLAI events, failing closed."""

from collections import Counter
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import Q
from django.utils import timezone

from crm.models import CrmEvent, EventRegistration

from .admin_member_progress_data import midnight
from .wrapped_stats_data import year_bounds


def _key(title, when):
    if not isinstance(title, str) or not isinstance(when, str):
        return None
    key = " ".join(title.split()).casefold()
    if not key or len(key) > 120 or len(when) not in (7, 10):
        return None
    return key, when


def event_labels(calendar, checked):
    """Some shows use YYYY-MM. Only accept unambiguous title and date pairs."""
    counts, eligible = Counter(), set()
    for pk, name, start, zone in calendar:
        try:
            local = start.astimezone(ZoneInfo(zone or "Australia/Melbourne")).date().isoformat()
        except (ValueError, ZoneInfoNotFoundError):
            continue
        for stamp in (local, local[:7]):
            key = _key(name, stamp)
            if key:
                counts[key] += 1
                if pk in checked:
                    eligible.add(key)
    return {key for key in eligible if counts[key] == 1}


def attendance(user, year):
    """Match a linked contact, or an unclaimed contact with the signed-in email."""
    begin, end = year_bounds(year, timezone.now())
    owner = Q(contact__user_id=user.pk)
    if user.email:
        owner |= Q(contact__user__isnull=True, contact__email=user.email.strip().lower())
    ids = set(EventRegistration.objects.filter(
        owner, checked_in_at__gte=midnight(begin), checked_in_at__lte=end, removed_at__isnull=True,
    ).values_list("event_id", flat=True))
    if not ids:
        return set()
    events = CrmEvent.objects.filter(
        start_at__gte=midnight(begin), start_at__lt=midnight(date(year + 1, 1, 1)),
    ).values_list("pk", "name", "start_at", "timezone")
    return event_labels(events, ids)


def allowed(photo, eligible):
    return _key(photo.get("event"), photo.get("date")) in eligible


def plan(view, eligible, valid_id):
    """Partition the provider plan. Keep links, images and unused metadata out of the result."""
    selected, denied = {}, set()
    for event in view.get("events") or []:
        label = _key(event.get("title"), event.get("date"))
        for photo in event.get("photos") or []:
            asset = valid_id(photo.get("asset_id"))
            if not asset or asset in selected or asset in denied:
                raise ValueError("Ambiguous media plan")
            if label in eligible:
                selected[asset] = label
            else:
                denied.add(asset)
            if len(selected) + len(denied) > 500:
                raise ValueError("Oversized media plan")
    if not selected:
        raise ValueError("No photos at checked-in events")
    return selected, sorted(denied)
