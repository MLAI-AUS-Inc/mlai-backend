"""Resolve the maker's event labels against the year's MLAI events, failing closed.

Any photo media-intel matches to the member from one of the year's MLAI events
is used. The member does not need a check-in at that event.
"""

from collections import Counter
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone

from crm.models import CrmEvent

from .admin_member_progress_data import midnight
from .wrapped_stats_data import year_bounds


def _key(title, when):
    if not isinstance(title, str) or not isinstance(when, str):
        return None
    key = " ".join(title.split()).casefold()
    if not key or len(key) > 120 or len(when) not in (7, 10):
        return None
    return key, when


def event_labels(calendar):
    """Some shows use YYYY-MM. Only accept unambiguous title and date pairs."""
    counts = Counter()
    for _pk, name, start, zone in calendar:
        try:
            local = start.astimezone(ZoneInfo(zone or "Australia/Melbourne")).date().isoformat()
        except (ValueError, ZoneInfoNotFoundError):
            continue
        for stamp in (local, local[:7]):
            key = _key(name, stamp)
            if key:
                counts[key] += 1
    return {key for key, count in counts.items() if count == 1}


def year_events(year):
    """The labels of the CRM's MLAI events in the Wrapped year."""
    begin, _ = year_bounds(year, timezone.now())
    events = CrmEvent.objects.filter(
        start_at__gte=midnight(begin), start_at__lt=midnight(date(year + 1, 1, 1)),
    ).values_list("pk", "name", "start_at", "timezone")
    return event_labels(events)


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
        raise ValueError("No photos at MLAI events this year")
    return selected, sorted(denied)
