"""Melbourne publication windows shared by Chat and both Socials MCP routes."""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

MELBOURNE = ZoneInfo("Australia/Melbourne")
LEAD = timedelta(minutes=10)
HORIZON = timedelta(days=180)

# Mon–Sun local wall-clock hours. Australian engagement windows and Shorts
# benchmarks, not account analytics. Sources and selection in socials-calendar.md.
PEAK_HOURS = {
    "facebook": (19, 19, 19, 18, 18, 10, 19),
    "instagram": (20, 20, 20, 20, 18, 19, 20),
    "linkedin": (9, 9, 9, 9, 9, 9, 19),
    "tiktok": (19, 19, 21, 9, 9, 14, 19),
    "twitter": (20, 19, 19, 19, 19, 20, 20),
    "youtube": (20, 20, 19, 19, 16, 19, 19),
}


def midnight(day):
    """UTC instant of a local date boundary, including 23- and 25-hour days."""
    return datetime.combine(day, time.min, MELBOURNE).astimezone(timezone.utc)


def first_free(platform, occupied, start, end, now):
    """Return the first future peak in the half-open calendar window, or None."""
    earliest = max(now + LEAD, start)
    day = earliest.astimezone(MELBOURNE).date()
    while day < end.astimezone(MELBOURNE).date():
        hour = PEAK_HOURS[platform][day.weekday()]
        peak = datetime.combine(day, time(hour), MELBOURNE).astimezone(timezone.utc)
        if peak > now + HORIZON:
            break
        if day not in occupied and earliest <= peak < end:
            return peak
        day += timedelta(days=1)
    return None


def occupied_days(rows, account_id, parse, *, exclude_id=None, marker=None):
    """Read only dates for this destination, even on hidden or multi-network jobs."""
    days = set()
    for raw in rows:
        if (exclude_id and raw.get("id") == exclude_id) or (marker and raw.get("externalId") == marker):
            continue
        if raw.get("status") == "draft":
            continue
        legs = raw.get("platforms")
        if not isinstance(legs, list) or not legs or not all(isinstance(leg, dict) for leg in legs):
            raise ValueError("Missing scheduler destination")
        matched = False
        for leg in legs:
            if leg.get("accountId") != account_id:
                continue
            matched = True
            if leg.get("status") in ("cancelled", "failed") and raw.get("status") != "published":
                continue
            when = leg.get("scheduledFor") or raw.get("scheduledFor") or leg.get("publishedAt")
            days.add(parse(when).astimezone(MELBOURNE).date())
            if leg.get("publishedAt"):
                days.add(parse(leg["publishedAt"]).astimezone(MELBOURNE).date())
        if not matched:
            raise ValueError("Unexpected scheduler destination")
    return days
