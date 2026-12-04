"""Melbourne dates and the bundled public holidays for coworking bookings."""

import logging
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.checks import Error, Info, register
from django.utils import timezone

from .coworking_calendar_data import parse_holiday_calendar


MELBOURNE = ZoneInfo("Australia/Melbourne")
FIXED_HOLIDAYS = frozenset({(1, 1), (1, 26), (4, 25), (12, 25), (12, 26)})
logger = logging.getLogger(__name__)


class CommitteeBookingRequired(ValueError):
    code = "committee_booking_required"

    def __init__(self):
        super().__init__(
            "MLAI coworking at Stone & Chalk requires a committee member on site "
            "on weekends and Melbourne public holidays. "
            "No committee member has booked for that date yet."
        )


def melbourne_today() -> date:
    return timezone.localdate(timezone=MELBOURNE)


@lru_cache(maxsize=1)
def _holiday_calendar() -> dict[int, dict[date, str]]:
    path = Path(__file__).with_name("melbourne_public_holidays.json")
    return parse_holiday_calendar(path.read_text(encoding="utf-8"))


def requires_committee_booking(booking_date: date) -> bool:
    if booking_date.weekday() >= 5:
        return True
    try:
        public_holidays = _holiday_calendar().get(booking_date.year)
    except (OSError, ValueError):
        logger.exception("Unable to load Melbourne coworking holiday calendar")
    else:
        if public_holidays is not None:
            return booking_date in public_holidays
        logger.warning("Melbourne coworking holiday calendar missing year %s", booking_date.year)
    return (booking_date.month, booking_date.day) in FIXED_HOLIDAYS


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
        return [Info(f"Melbourne coworking holiday calendar missing years: {years}", id="roo.I001")]
    return []
