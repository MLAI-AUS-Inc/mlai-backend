from datetime import date, datetime, timezone
from unittest.mock import patch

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

    def test_coverage_gap_notifies_booking_channel_and_each_remaining_attendee(self):
        from .services import CoworkingService

        with (
            patch('integrations.services.slack.SlackService.get_channel_id_by_name', return_value='CBOOKINGS') as resolve,
            patch('integrations.services.slack.SlackService.send_message', return_value=(True, '123')) as public,
            patch('integrations.services.slack.SlackService.send_dm', return_value=(True, '456')) as private,
        ):
            CoworkingService._notify_coworking_coverage_gap(
                date(2026, 12, 26), ('UFIRST', 'USECOND'), 'UOPENER',
            )
        resolve.assert_called_once_with('cowork-and-chill-melbourne')
        public.assert_called_once()
        channel, text = public.call_args.args
        self.assertEqual(channel, 'CBOOKINGS')
        self.assertIn('2026-12-26', text)
        self.assertIn('last booked committee member has cancelled', text)
        self.assertIn('arrange access with another committee member', text)
        self.assertNotIn("couldn't confirm private notification", text)
        self.assertNotIn('UFIRST', text)
        self.assertNotIn('USECOND', text)
        self.assertEqual([call.args[0] for call in private.call_args_list], ['UFIRST', 'USECOND'])
        for call in private.call_args_list:
            text = call.args[1]
            self.assertIn('2026-12-26', text)
            self.assertIn('<#CBOOKINGS>', text)
            self.assertIn('post updates there', text)
            self.assertIn('Access is not confirmed', text)
            self.assertIn('cancel your booking through Roo', text)
            self.assertIn('usual cancellation and refund rules apply', text)

    def test_channel_delivery_failure_or_missing_channel_does_not_prevent_attendee_dms(self):
        from .services import CoworkingService

        cases = (
            ({'return_value': None}, {'return_value': (True, '123')}),
            ({'side_effect': RuntimeError('Slack unavailable')}, {'return_value': (True, '123')}),
            ({'return_value': 'CBOOKINGS'}, {'return_value': (False, None)}),
            ({'return_value': 'CBOOKINGS'}, {'side_effect': RuntimeError('Slack unavailable')}),
        )
        for resolve_result, send_result in cases:
            with (
                self.subTest(resolve=resolve_result, send=send_result),
                patch('integrations.services.slack.SlackService.get_channel_id_by_name', **resolve_result),
                patch('integrations.services.slack.SlackService.send_message', **send_result),
                patch('integrations.services.slack.SlackService.send_dm', return_value=(True, '456')) as private,
                self.assertLogs('roo.services', level='WARNING'),
            ):
                CoworkingService._notify_coworking_coverage_gap(date(2026, 12, 26), ('UFIRST', 'USECOND'), 'UOPENER')
                self.assertEqual(private.call_count, 2)
                if resolve_result.get('return_value') is None:
                    self.assertIn('#cowork-and-chill-melbourne', private.call_args.args[1])

    def test_failed_or_unavailable_attendee_dm_does_not_stop_other_notifications(self):
        from .services import CoworkingService

        for failed in ((False, None), RuntimeError('Slack unavailable')):
            with (
                self.subTest(failed=failed),
                patch('integrations.services.slack.SlackService.get_channel_id_by_name', return_value='CBOOKINGS'),
                patch('integrations.services.slack.SlackService.send_message', return_value=(True, '123')) as public,
                patch('integrations.services.slack.SlackService.send_dm', side_effect=[failed, (True, '456')]) as private,
                self.assertLogs('roo.services', level='WARNING'),
            ):
                CoworkingService._notify_coworking_coverage_gap(
                    date(2026, 12, 26), (None, '', 'UFIRST', 'USECOND'), None,
                )
                public.assert_called_once()
                self.assertEqual([call.args[0] for call in private.call_args_list], ['UFIRST', 'USECOND'])
                self.assertIn('private notification for 3 members', public.call_args.args[1])

    def test_unconfirmed_attendee_count_is_shared_without_identities_with_channel_and_cancelling_opener(self):
        from .services import CoworkingService

        with (
            patch('integrations.services.slack.SlackService.get_channel_id_by_name', return_value='CBOOKINGS'),
            patch('integrations.services.slack.SlackService.send_message', return_value=(True, '123')) as public,
            patch('integrations.services.slack.SlackService.send_dm', side_effect=[
                (False, None), RuntimeError('Slack unavailable'), (True, '456'), (True, '789'),
            ]) as private,
            self.assertLogs('roo.services', level='WARNING'),
        ):
            CoworkingService._notify_coworking_coverage_gap(
                date(2026, 12, 26), (None, None, '', 'UFAILED', 'UERROR', 'UOK'), 'UOPENER',
            )
        self.assertEqual([call.args[0] for call in private.call_args_list],
                         ['UFAILED', 'UERROR', 'UOK', 'UOPENER'])
        public.assert_called_once()
        for text in (public.call_args.args[1], private.call_args.args[1]):
            self.assertIn('private notification for 5 members booked for 2026-12-26', text)
            self.assertIn('no linked Slack account', text)
            self.assertIn("DM delivery wasn't confirmed", text)
            self.assertIn('Please help contact them', text)
            for recipient in ('UFAILED', 'UERROR', 'UOK', 'UOPENER'):
                self.assertNotIn(recipient, text)
            self.assertNotIn('@', text)
        self.assertIn('<#CBOOKINGS>', private.call_args.args[1])

    def test_failed_channel_and_opener_delivery_do_not_raise_or_stop_remaining_attendee_dms(self):
        from .services import CoworkingService

        for failed in ((False, None), RuntimeError('Slack unavailable')):
            with (
                self.subTest(failed=failed),
                patch('integrations.services.slack.SlackService.get_channel_id_by_name', return_value='CBOOKINGS'),
                patch('integrations.services.slack.SlackService.send_message', side_effect=RuntimeError('Slack unavailable')) as public,
                patch('integrations.services.slack.SlackService.send_dm', side_effect=[(True, '456'), failed]) as private,
                self.assertLogs('roo.services', level='WARNING'),
            ):
                CoworkingService._notify_coworking_coverage_gap(
                    date(2026, 12, 26), (None, 'UOK'), 'UOPENER',
                )
                public.assert_called_once()
                self.assertEqual([call.args[0] for call in private.call_args_list], ['UOK', 'UOPENER'])
                self.assertIn('private notification for 1 member booked for 2026-12-26', private.call_args.args[1])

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
