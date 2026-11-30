"""Melbourne dates and the bundled public holidays for coworking bookings."""

import json
import logging
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.checks import Error, register
from django.utils import timezone


MELBOURNE = ZoneInfo("Australia/Melbourne")
logger = logging.getLogger(__name__)


class CommitteeBookingRequired(ValueError):
    code = "committee_booking_required"

    def __init__(self):
        super().__init__(
            "MLAI coworking at Stone & Chalk requires a committee member on site "
            "on weekends and Melbourne public holidays. "
            "No committee member has booked for that date yet."
        )


class CoworkingCalendarUnavailable(ValueError):
    code = "coworking_calendar_unavailable"

    def __init__(self):
        super().__init__("Coworking booking is temporarily unavailable for that date.")


def melbourne_today() -> date:
    return timezone.localdate(timezone=MELBOURNE)


@lru_cache(maxsize=1)
def _holiday_calendar() -> dict[int, frozenset[date]]:
    path = Path(__file__).with_name("melbourne_public_holidays.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected public holidays grouped by year")
    calendar = {}
    for year, holidays in data.items():
        if not isinstance(holidays, dict) or not holidays:
            raise ValueError(f"Missing Melbourne public holidays for {year}")
        dates = frozenset(date.fromisoformat(day) for day in holidays)
        if any(str(day.year) != year for day in dates):
            raise ValueError(f"Melbourne public holiday filed under the wrong year: {year}")
        calendar[int(year)] = dates
    return calendar


def requires_committee_booking(booking_date: date) -> bool:
    try:
        public_holidays = _holiday_calendar()[booking_date.year]
    except (KeyError, OSError, ValueError):
        logger.exception("Melbourne coworking holiday calendar unavailable for %s", booking_date.year)
        raise CoworkingCalendarUnavailable() from None
    return booking_date.weekday() >= 5 or booking_date in public_holidays


@register(deploy=True)
def check_coworking_calendar(app_configs, **kwargs):
    today = melbourne_today()
    last_booking_date = today + timedelta(
        days=max(7, getattr(settings, "COWORKING_BOOKING_ADVANCE_DAYS", 30))
    )
    try:
        calendar = _holiday_calendar()
    except (OSError, ValueError) as exc:
        return [Error(f"Invalid Melbourne coworking holiday calendar: {exc}", id="roo.E001")]
    missing_years = set(range(today.year, last_booking_date.year + 1)) - calendar.keys()
    if missing_years:
        years = ", ".join(map(str, sorted(missing_years)))
        return [Error(f"Melbourne coworking holiday calendar missing years: {years}", id="roo.E001")]
    return []
