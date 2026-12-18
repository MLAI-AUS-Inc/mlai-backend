"""Melbourne dates and the bundled public holidays for coworking bookings."""

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.checks import Error, Info, register
from django.utils import timezone

from .coworking_calendar_data import parse_holiday_calendar


MELBOURNE = ZoneInfo("Australia/Melbourne")
ROO_ADVANCE_DAYS = 7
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


class LastCommitteeCancellationBlocked(ValueError):
    code = "last_committee_cancellation_blocked"

    def __init__(self, booking_date: date):
        super().__init__(
            f"You’re the only committee opener for {booking_date.isoformat()}, "
            "and others are still booked.\n\n"
            "1. Ask another active committee member to book the same date.\n"
            "2. If nobody can open, alert attendees in #cowork-and-chill-melbourne "
            "and privately. Ask them to cancel, or ask a Points Admin to help.\n"
            "3. Once a replacement is booked or all other bookings are cancelled, "
            "try cancelling again.\n\n"
            "Your booking is still active and your points stay committed until you cancel. "
            "Refunds follow the usual cutoff."
        )


def melbourne_today(at: datetime | None = None) -> date:
    return timezone.localdate(at, MELBOURNE)


def melbourne_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=MELBOURNE)


@dataclass(frozen=True)
class BookingWindow:
    today: date
    advance_days: int

    @property
    def last_date(self) -> date:
        return self.today + timedelta(days=self.advance_days)

    def includes(self, day: date) -> bool:
        return self.today <= day <= self.last_date

    def validate(self, day: date) -> None:
        if self.includes(day):
            return
        if day < self.today:
            raise ValueError("Cannot book dates in the past")
        raise ValueError(f"Cannot book more than {self.advance_days} days in advance")


def booking_window(*, for_roo_api: bool = False) -> BookingWindow:
    """Read the current Melbourne booking window, including Roo's API limit."""
    advance_days = getattr(settings, "COWORKING_BOOKING_ADVANCE_DAYS", 30)
    if for_roo_api:
        advance_days = min(advance_days, ROO_ADVANCE_DAYS)
    return BookingWindow(melbourne_today(), advance_days)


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
    window = booking_window()
    try:
        calendar = _holiday_calendar()
    except (OSError, ValueError) as exc:
        return [Error(f"Invalid Melbourne coworking holiday calendar: {exc}", id="roo.E001")]
    missing_years = set(range(window.today.year, window.last_date.year + 1)) - calendar.keys()
    if missing_years:
        years = ", ".join(map(str, sorted(missing_years)))
        return [Info(f"Melbourne coworking holiday calendar missing years: {years}", id="roo.I001")]
    return []
