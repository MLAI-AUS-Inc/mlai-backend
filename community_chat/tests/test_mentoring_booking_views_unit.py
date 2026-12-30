"""Instant-booking HTTP authority, compatibility and recovery contracts."""
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.db.models import Q

from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import mentoring_booking_views as views
from mentoring.calendar_copy import _fold, _text
from mentoring.calendars.errors import CalendarError
from mentoring.models import MentorSession
from mentoring.service import MentoringError


@override_settings(MENTOR_BOOKING_ENABLED=True)
class InstantBookingViewTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=7, is_authenticated=True, is_active=True)
        self.factory = APIRequestFactory()

    def call(self, view, method='get', payload=None, authenticated=True, **kwargs):
        request = getattr(self.factory, method)('/', payload or {}, format='json')
        if authenticated:
            force_authenticate(request, user=self.user)
        return view.as_view(throttle_classes=[])(request, **kwargs)

    def test_booking_ignores_payload_owner_and_waits_for_durable_confirmation(self):
        attempt = SimpleNamespace(status='provisioning')
        payload = {'quote':'reviewed', 'brief':{'stage':'seed'}, 'client_request_id':str(uuid.uuid4()), 'founder_id':999}
        with patch.object(views.instant_booking, 'book', return_value=attempt) as book, patch.object(
            views.instant_booking, 'serialize_attempt', return_value={'status':'provisioning'}
        ):
            response = self.call(views.MentorInstantBookingView, 'post', payload)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertIs(book.call_args.kwargs['founder'], self.user)
        self.assertNotIn('founder_id', book.call_args.kwargs)

    def test_confirmed_retry_returns_confirmed_result(self):
        with patch.object(views.instant_booking, 'book', return_value=SimpleNamespace(status='confirmed')), patch.object(
            views.instant_booking, 'serialize_attempt', return_value={'status':'confirmed'}
        ):
            response = self.call(views.MentorInstantBookingView, 'post', {'quote':'q'})
        self.assertEqual(response.status_code, 201)

    def test_quote_identity_is_authenticated_not_payload(self):
        with patch.object(views.instant_booking, 'make_quote', return_value={'quote':'q'}) as quote:
            self.call(views.MentorBookingQuoteView, 'post', {'mentor_id':3,'starts_at':'time','expected_price':60,'founder_id':999})
        self.assertIs(quote.call_args.kwargs['founder'], self.user)
        self.assertEqual(quote.call_args.kwargs['expected_price'], 60)

    @override_settings(MENTOR_INSTANT_BOOKING_ENABLED=False)
    def test_recovery_remains_accessible_when_new_admission_is_disabled(self):
        with patch.object(views.instant_booking, 'list_attempts', return_value=[]) as recover:
            response = self.call(views.MentorBookingAttemptListView)
        self.assertEqual(response.data, {'attempts':[]})
        recover.assert_called_once_with(self.user)

    def test_cancel_uses_participant_identity(self):
        attempt_id = uuid.uuid4()
        with patch.object(views.instant_booking, 'cancel_attempt', return_value=object()) as cancel, patch.object(
            views.instant_booking, 'serialize_attempt', return_value={'status':'cancelled'}
        ):
            response = self.call(views.MentorBookingAttemptCancelView, 'post', {'user_id':999}, attempt_id=attempt_id)
        cancel.assert_called_once_with(attempt_id, self.user)
        self.assertEqual(response.data['status'], 'cancelled')

    def test_provider_errors_never_return_provider_details(self):
        with patch.object(views.instant_booking, 'make_quote', side_effect=CalendarError('private-upstream-data')):
            response = self.call(views.MentorBookingQuoteView, 'post', {})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['code'], 'calendar_unavailable')
        self.assertNotIn('private-upstream-data', str(response.data))

    def test_expired_quote_is_business_conflict(self):
        with patch.object(views.instant_booking, 'make_quote', side_effect=MentoringError('quote_expired','Review again.',409)):
            response = self.call(views.MentorBookingQuoteView, 'post', {})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'quote_expired')

    def test_anonymous_cannot_submit_or_recover(self):
        for view in (views.MentorInstantBookingView, views.MentorBookingAttemptListView):
            self.assertIn(self.call(view, authenticated=False).status_code, (401,403))

    @override_settings(MENTOR_BOOKING_ENABLED=False)
    def test_parent_flag_precedes_auth_and_side_effects(self):
        with patch.object(views.instant_booking, 'book') as book:
            response = self.call(views.MentorInstantBookingView, 'post', authenticated=False)
        self.assertEqual(response.status_code, 404)
        book.assert_not_called()

    def test_new_routes_are_registered_and_provider_views_are_non_atomic(self):
        for path, cls in (
            ('mentor/bookings/',views.MentorInstantBookingView),
            ('mentor/bookings/quote/',views.MentorBookingQuoteView),
            ('mentor/booking-attempts/',views.MentorBookingAttemptListView),
        ):
            callback = resolve('/api/v1/community-chat/' + path).func
            self.assertIs(callback.view_class, cls)
            self.assertIn('default', callback._non_atomic_requests)


@override_settings(MENTOR_BOOKING_ENABLED=True)
class CalendarCopyTests(SimpleTestCase):
    def setUp(self):
        tz = ZoneInfo('Australia/Melbourne')
        self.session = SimpleNamespace(
            pk=uuid.uuid4(), starts_at=datetime(2027, 4, 4, 2, 15, tzinfo=tz, fold=0),
            ends_at=datetime(2027, 4, 4, 2, 15, tzinfo=tz, fold=1),
            updated_at=datetime(2027, 3, 1, tzinfo=tz), notification_status='pending',
            location_type='video', meeting_status='created',
            meet_link='https://meet.google.com/abc-defg-hij',
            brief='private', email='person@example.org', price_roo=80,
        )
        self.path = f'/api/v1/community-chat/mentor/sessions/{self.session.pk}/calendar.ics'
        self.view = resolve(self.path).func.view_class.as_view(throttle_classes=[])
        self.manager = self.enterContext(patch.object(MentorSession, 'objects'))
        self.query = self.manager.filter.return_value.only.return_value
        self.query.first.return_value = self.session

    def get(self, user=1):
        request = APIRequestFactory().get(self.path)
        if user:
            force_authenticate(request, user=SimpleNamespace(pk=user, is_authenticated=True))
        return self.view(request, session_id=self.session.pk)

    def test_dst_and_repeat_download_while_invitation_pending(self):
        with patch('mentoring.calendars.service.invite_attendees') as invite:
            response = self.get()
            self.assertEqual(self.get(2).content, response.content)
            invite.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertIn('text/calendar', response['Content-Type'])
        self.assertIn('.ics', response['Content-Disposition'])
        data = response.content.decode().replace('\r\n ', '')
        self.assertIn('DTSTART:20270403T151500Z\r\nDTEND:20270403T161500Z', data)
        self.assertIn('DESCRIPTION:Join Google Meet: ' + self.session.meet_link, data)
        for private in ('ATTENDEE', 'ORGANIZER', 'METHOD:', str(self.session.pk),
                        self.session.brief, self.session.email, 'Roo'):
            self.assertNotIn(private, data)
        self.assertEqual(data.count('UID:'), 1)
        self.assertEqual(self.session.notification_status, 'pending')

    def test_scope_and_status_checked_on_every_read(self):
        self.assertIn(self.get(None).status_code, (401, 403))
        self.manager.filter.assert_not_called()
        self.query.first.return_value = None
        self.assertEqual(self.get(3).status_code, 404)
        args, kwargs = self.manager.filter.call_args
        self.assertEqual(args, (Q(founder_id=3) | Q(mentor__user_id=3),))
        self.assertEqual(kwargs['status'], 'accepted')
        self.assertEqual(kwargs['pk'], self.session.pk)
        self.assertIn('ends_at__gt', kwargs)

    def test_reject_unverified_or_injected_link(self):
        self.session.meeting_status = 'pending'
        self.assertEqual(self.get().status_code, 409)
        self.session.meeting_status = 'created'
        self.session.meet_link += '\r\nATTENDEE:other'
        self.assertEqual(self.get().status_code, 409)

    def test_fold_at_octet_boundary_and_escape_text(self):
        value = _text('a,b;c\\d\r\né' * 12)
        self.assertTrue(value.startswith('a\\,b\\;c\\\\d\\né'))
        lines = _fold(value).split(b'\r\n')
        self.assertTrue(all(len(line) <= 75 for line in lines))
        self.assertEqual(''.join(line.decode().lstrip() for line in lines), value)
