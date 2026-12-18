from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.checks import Error, Info
from django.test import SimpleTestCase, override_settings

from .coworking_calendar import (
    _holiday_calendar, check_coworking_calendar, melbourne_today, requires_committee_booking,
)


class CoworkingCalendarTests(SimpleTestCase):
    def test_availability_applies_coverage_only_to_known_requesters_on_bookable_restricted_days(self):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from .coworking_calendar import BookingWindow, CommitteeBookingRequired
        from .views import CoworkingViewSet

        day = date(2026, 12, 26)
        for known, covered, available, in_window, restricted, expected in (
            (True, False, 10, True, True, False),
            (True, True, 10, True, True, True),
            (False, False, 10, True, True, True),
            (True, False, 0, True, True, False),
            (True, False, 10, False, True, False),
            (True, False, 10, True, False, True),
        ):
            with (
                self.subTest(known=known, covered=covered, available=available,
                             in_window=in_window, restricted=restricted),
                patch('roo.views.booking_window', return_value=BookingWindow(day, 7 if in_window else 0)),
                patch('roo.views.PointsService.get_user_by_slack_id', return_value=object() if known else None),
                patch('roo.views.CoworkingService.get_standard_coworking_cost', return_value=8),
                patch('roo.views.CoworkingService.quote', return_value=(8, False)),
                patch('roo.views.CoworkingService.check_availability', return_value=(available, 10)),
                patch('roo.views.requires_committee_booking', return_value=restricted),
                patch('roo.views.CoworkingService._committee_check_in_required',
                      side_effect=None if covered else CommitteeBookingRequired()) as coverage,
            ):
                request = Request(APIRequestFactory().get('/availability/', {
                    'date': day.isoformat() if in_window else '2026-12-27',
                    'days': 1, 'slack_user_id': 'UMEMBER',
                }))
                response = CoworkingViewSet().availability(request)
                self.assertIs(response.data[0]['is_bookable'], expected)
                self.assertEqual(response.data[0]['available_slots'], available)
                self.assertEqual(response.data[0]['cost_points'], 8)
                if known and available > 0 and in_window and restricted:
                    coverage.assert_called_once()
                else:
                    coverage.assert_not_called()

    def test_cancellation_requires_replacement_only_when_other_members_rely_on_last_committee(self):
        from .coworking_calendar import LastCommitteeCancellationBlocked
        from .services import CoworkingService

        for day, committee, members, replacement, blocked in (
            (date(2026, 12, 26), True, True, False, True),  # weekend
            (date(2026, 12, 25), True, True, False, True),  # holiday
            (date(2026, 12, 24), True, True, False, False),  # normal weekday
            (date(2026, 12, 19), True, True, False, False),  # historical
            (date(2026, 12, 26), False, True, False, False),  # ordinary attendee
            (date(2026, 12, 26), True, False, False, False),  # nobody relies on opener
            (date(2026, 12, 26), True, True, True, False),  # replacement booked
        ):
            with (
                self.subTest(day=day, committee=committee, members=members, replacement=replacement),
                patch('roo.services.melbourne_today', return_value=date(2026, 12, 24)),
                patch('roo.services.User.objects.filter') as users,
                patch('roo.services.CoworkingBooking.objects.filter') as bookings,
            ):
                users.return_value.filter.return_value.exists.return_value = committee
                remaining = bookings.return_value.exclude.return_value
                remaining.exists.return_value = members
                remaining.filter.return_value.exists.return_value = replacement
                booking = SimpleNamespace(pk=uuid4(), user_id=1, date=day)
                if blocked:
                    with self.assertRaises(LastCommitteeCancellationBlocked) as raised:
                        CoworkingService._check_cancellation_coverage(booking)
                    self.assertIn(day.isoformat(), str(raised.exception))
                    self.assertIn('another active committee member to book the same date', str(raised.exception))
                    self.assertIn('booking is still active', str(raised.exception))
                    bookings.return_value.exclude.assert_called_once_with(pk=booking.pk)
                    bookings.assert_called_once_with(date=day, status='booked')
                else:
                    CoworkingService._check_cancellation_coverage(booking)

    def test_last_committee_cancellation_returns_actionable_conflict_without_slack_delivery(self):
        from rest_framework.parsers import JSONParser
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from .coworking_calendar import LastCommitteeCancellationBlocked
        from .views import CoworkingViewSet

        owner = object()
        booking = SimpleNamespace(id=uuid4(), user=owner)
        with (
            patch('roo.views.PointsService.get_user_by_slack_id', return_value=owner),
            patch('roo.views.CoworkingBooking.objects.get', return_value=booking),
            patch('roo.views.CoworkingService.cancel', side_effect=LastCommitteeCancellationBlocked(date(2026, 12, 26))),
            patch('integrations.services.slack.SlackService.send_message') as public,
            patch('integrations.services.slack.SlackService.send_dm') as private,
        ):
            request = Request(APIRequestFactory().post('/cancel/', {
                'slack_user_id': 'UCOMMITTEE', 'booking_id': str(booking.id),
            }, format='json'), parsers=[JSONParser()])
            response = CoworkingViewSet().cancel(request)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'last_committee_cancellation_blocked')
        self.assertIn('2026-12-26', response.data['error'])
        self.assertIn('#cowork-and-chill-melbourne', response.data['error'])
        self.assertIn('try cancelling again', response.data['error'])
        self.assertIn('Once a replacement is booked or all other bookings are cancelled', response.data['error'])
        self.assertIn('and privately', response.data['error'])
        self.assertIn('Ask everyone to cancel their own booking', response.data['error'])
        self.assertIn('points stay committed until you cancel', response.data['error'])
        self.assertIn('Refunds follow the usual cutoff', response.data['error'])
        public.assert_not_called()
        private.assert_not_called()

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
