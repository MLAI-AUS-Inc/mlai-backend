from datetime import date, datetime, timezone
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .coworking_calendar import (
    CoworkingCalendarUnavailable, check_coworking_calendar, melbourne_today,
    requires_committee_booking,
)


class CoworkingCalendarTests(SimpleTestCase):
    def test_weekend_public_holiday_and_substitute_day_require_coverage(self):
        for day in (date(2026, 12, 5), date(2026, 12, 6), date(2026, 12, 25),
                    date(2026, 12, 28), date(2027, 10, 1), date(2027, 12, 27)):
            with self.subTest(day=day):
                self.assertTrue(requires_committee_booking(day))
        self.assertFalse(requires_committee_booking(date(2026, 12, 24)))

    def test_missing_year_fails_closed_and_is_logged(self):
        with (
            patch("roo.coworking_calendar._holiday_calendar", return_value={}),
            self.assertLogs("roo.coworking_calendar", level="ERROR"),
            self.assertRaises(CoworkingCalendarUnavailable),
        ):
            requires_committee_booking(date(2028, 1, 4))

    @override_settings(COWORKING_BOOKING_ADVANCE_DAYS=30)
    @patch("roo.coworking_calendar.timezone.now", return_value=datetime(
        2026, 12, 9, 13, 30, tzinfo=timezone.utc,
    ))
    def test_deploy_check_uses_melbourne_date_and_covers_january(self, _now):
        self.assertEqual(melbourne_today(), date(2026, 12, 10))
        self.assertEqual(check_coworking_calendar(None), [])
        with patch("roo.coworking_calendar._holiday_calendar", return_value={2026: set()}):
            errors = check_coworking_calendar(None)
        self.assertEqual(len(errors), 1)
        self.assertIn("2027", errors[0].msg)
