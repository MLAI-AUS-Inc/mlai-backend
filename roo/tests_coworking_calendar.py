from datetime import date, datetime, timezone
from unittest.mock import patch

from django.core.checks import Error, Info
from django.test import SimpleTestCase, override_settings

from .coworking_calendar import (
    _holiday_calendar, check_coworking_calendar, melbourne_today, requires_committee_booking,
)


class CoworkingCalendarTests(SimpleTestCase):
    def test_weekend_public_holiday_and_substitute_day_require_coverage(self):
        for day in (date(2026, 12, 5), date(2026, 12, 6), date(2026, 12, 25),
                    date(2026, 12, 28), date(2027, 10, 1), date(2027, 12, 27)):
            with self.subTest(day=day):
                self.assertTrue(requires_committee_booking(day))
        self.assertFalse(requires_committee_booking(date(2026, 12, 24)))

    def test_weekend_skips_calendar_read(self):
        with patch("roo.coworking_calendar._holiday_calendar") as calendar:
            self.assertTrue(requires_committee_booking(date(2029, 1, 6)))
            calendar.assert_not_called()

    def test_missing_year_uses_fixed_holidays_and_regular_weekdays(self):
        with (
            patch("roo.coworking_calendar._holiday_calendar", return_value={}),
            self.assertLogs("roo.coworking_calendar", level="WARNING") as logs,
        ):
            self.assertTrue(requires_committee_booking(date(2029, 1, 1)))
            self.assertFalse(requires_committee_booking(date(2029, 1, 2)))
        self.assertIn("missing year 2029", logs.output[0])

    def test_unreadable_or_invalid_calendar_uses_same_fallback(self):
        for error in (OSError("unreadable"), ValueError("invalid")):
            with (
                self.subTest(error=error),
                patch("roo.coworking_calendar._holiday_calendar", side_effect=error),
                self.assertLogs("roo.coworking_calendar", level="ERROR"),
            ):
                for day in (date(2029, 1, 1), date(2029, 1, 26), date(2029, 4, 25),
                            date(2029, 12, 25), date(2029, 12, 26)):
                    self.assertTrue(requires_committee_booking(day))
                self.assertFalse(requires_committee_booking(date(2029, 1, 2)))

    @override_settings(COWORKING_BOOKING_ADVANCE_DAYS=30)
    @patch("roo.coworking_calendar.timezone.now", return_value=datetime(
        2026, 12, 9, 13, 30, tzinfo=timezone.utc,
    ))
    def test_deploy_check_uses_melbourne_date_and_covers_january(self, _now):
        self.assertEqual(melbourne_today(), date(2026, 12, 10))
        self.assertEqual(check_coworking_calendar(None), [])
        with patch("roo.coworking_calendar._holiday_calendar", return_value={2026: set()}):
            messages = check_coworking_calendar(None)
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], Info)
        self.assertIn("2027", messages[0].msg)

    def test_invalid_calendar_is_a_deployment_error(self):
        with patch("roo.coworking_calendar._holiday_calendar", side_effect=ValueError("bad JSON")):
            messages = check_coworking_calendar(None)
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], Error)

    def test_compact_date_key_is_invalid(self):
        _holiday_calendar.cache_clear()
        self.addCleanup(_holiday_calendar.cache_clear)
        with patch("roo.coworking_calendar.Path.read_text", return_value='{"2029":{"20290101":"New Year"}}'):
            messages = check_coworking_calendar(None)
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], Error)
        self.assertIn("20290101", messages[0].msg)
