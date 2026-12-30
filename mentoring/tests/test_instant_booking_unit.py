"""Safety ordering and payload binding without database or network access."""
import unittest
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.utils import timezone as django_timezone

from mentoring.calendars.errors import CalendarError
from mentoring.management.commands import run_mentor_booking_worker as worker
from mentoring import instant_booking as instant
from mentoring.service import MentoringError


class InstantBookingUnitTests(unittest.TestCase):
    def test_signed_quote_binds_free_session_without_changing_mentor_rate(self):
        user = SimpleNamespace(pk=10, email='founder@example.org')
        profile = SimpleNamespace(
            pk=7, user_id=20, price_roo=80, session_minutes=30, location_type='video',
            timezone='UTC', booking_revision=1, meeting_artifact_policy={},
            buffer_before_minutes=0, buffer_after_minutes=0,
        )
        start = datetime(2027, 1, 5, 10, tzinfo=timezone.utc)
        with patch.object(instant.MentoringService, '_get_active_mentor', return_value=profile), \
             patch.object(instant, '_ready', return_value={}), \
             patch.object(instant, 'availability', return_value=[start]), \
             patch.object(instant.arcade_passes, 'available', return_value=True) as available:
            result = instant.make_quote(
                founder=user, mentor_id=7, starts_at=start.isoformat(), expected_price=80,
            )
        available.assert_called_once_with(user, 'mentorship', 80)
        self.assertEqual(result['price_roo'], 80)
        self.assertTrue(result['arcade_pass'])
        self.assertTrue(instant._load_quote(result['quote'], user)['arcade_pass'])

    def test_failed_instant_booking_restores_pass_without_minting_points(self):
        from mentoring import service
        founder = SimpleNamespace(pk=10)
        mentor = SimpleNamespace(pk=20, full_name='Mentor')
        session = MagicMock(
            pk=uuid.uuid4(), founder_id=10, founder=founder, mentor=SimpleNamespace(user=mentor),
            status='provisioning', charge_ledger_entry_id=None, release_ledger_entry_id=None,
            booking_snapshot={'arcade_pass': True},
        )
        attempt = MagicMock(session=session, generation=1, provider_started=False)
        with patch.object(service.arcade_passes, 'restore') as restore, \
             patch.object(service.PointsService, 'refund') as refund:
            instant._cancel_local(attempt)
        restore.assert_called_once_with(founder, 'mentorship', str(session.pk))
        refund.assert_not_called()
        result = instant.serialize_attempt(attempt, founder)
        self.assertEqual(result['payment_status'], 'refunded')
        self.assertTrue(result['arcade_pass'])
        self.assertIn('pass has been restored', result['detail'])
        self.assertNotIn('Arcade', instant.serialize_attempt(attempt, mentor)['detail'])

    def test_existing_matching_attempt_returns_before_quote_or_provider_validation(self):
        user=SimpleNamespace(pk=10)
        existing=object()
        with patch.object(instant,'_previous',return_value=existing), \
                patch.object(instant,'_load_quote',side_effect=AssertionError('expired quote revalidated')), \
                patch.object(instant,'_calendars',side_effect=AssertionError('provider queried')):
            result=instant.book(founder=user,quote='previous-quote',brief={'a':'b'},client_request_id=str(uuid.uuid4()))
        self.assertIs(result,existing)

    def test_digest_captures_brief_and_quote_changes(self):
        a=instant._json_digest({'quote':'one','brief':{'stage':'idea'}})
        self.assertEqual(a,instant._json_digest({'brief':{'stage':'idea'},'quote':'one'}))
        self.assertNotEqual(a,instant._json_digest({'quote':'one','brief':{'stage':'changed'}}))
        self.assertNotEqual(a,instant._json_digest({'quote':'two','brief':{'stage':'idea'}}))

    def test_cross_account_quote_is_rejected(self):
        with patch.object(instant.signing,'loads',return_value={'founder_id':99}):
            with self.assertRaises(MentoringError) as caught:
                instant._load_quote('token',SimpleNamespace(pk=10))
        self.assertEqual(caught.exception.code,'invalid_quote')

    def test_invalid_or_expired_quote_is_recoverable(self):
        with self.assertRaises(MentoringError) as caught:
            instant._load_quote('not-signed',SimpleNamespace(pk=10))
        self.assertEqual(caught.exception.code,'quote_expired')


class ReservationBackfillUnitTests(unittest.TestCase):
    def backfill(self, rows):
        import importlib
        from unittest.mock import MagicMock
        module=importlib.import_module('mentoring.migrations.0003_instant_bookings')
        session_model=MagicMock();reservation_model=MagicMock()
        session_model.objects.using.return_value.filter.return_value.select_related.return_value.order_by.return_value.iterator.return_value=iter(rows)
        apps=MagicMock();apps.get_model.side_effect=[session_model,reservation_model]
        editor=SimpleNamespace(connection=SimpleNamespace(alias='synthetic'))
        return module,apps,editor,reservation_model

    def test_backfill_uses_legacy_meeting_times_without_new_buffers(self):
        from datetime import datetime,timedelta,timezone
        start=datetime(2026,11,8,10,tzinfo=timezone.utc)
        row=SimpleNamespace(pk=uuid.uuid4(),founder_id=2,mentor=SimpleNamespace(user_id=1),starts_at=start,ends_at=start+timedelta(minutes=30))
        module,apps,editor,reservation=self.backfill([row])
        module.backfill_reservations(apps,editor)
        self.assertEqual(reservation.call_count,2)
        for call in reservation.call_args_list:
            self.assertEqual(call.kwargs['starts_at'],row.starts_at)
            self.assertEqual(call.kwargs['ends_at'],row.ends_at)
        reservation.objects.using.return_value.bulk_create.assert_called_once()

    def test_cross_role_legacy_overlap_aborts_before_any_backfill_write(self):
        from datetime import datetime,timedelta,timezone
        start=datetime(2026,11,8,10,tzinfo=timezone.utc)
        rows=[SimpleNamespace(pk=uuid.uuid4(),founder_id=2,mentor=SimpleNamespace(user_id=1),starts_at=start,ends_at=start+timedelta(minutes=30)),
              SimpleNamespace(pk=uuid.uuid4(),founder_id=1,mentor=SimpleNamespace(user_id=3),starts_at=start+timedelta(minutes=15),ends_at=start+timedelta(minutes=45))]
        module,apps,editor,reservation=self.backfill(rows)
        with self.assertRaisesRegex(RuntimeError,'overlapping sessions'):
            module.backfill_reservations(apps,editor)
        reservation.objects.using.return_value.bulk_create.assert_not_called()


class WorkerBudgetUnitTests(unittest.TestCase):
    def test_quarantined_cleanup_backoff_is_capped(self):
        first=SimpleNamespace(status='cancelled',cleanup_pending=True,generation=4)
        later=SimpleNamespace(status='cancelled',cleanup_pending=True,generation=5)
        old=SimpleNamespace(status='cancelled',cleanup_pending=True,generation=100)
        self.assertEqual(instant._retry_wait_seconds(first),30)
        self.assertEqual(instant._retry_wait_seconds(later),60)
        self.assertEqual(instant._retry_wait_seconds(old),3600)

    def test_tick_stops_between_provider_operations_after_wall_clock_budget(self):
        from unittest.mock import MagicMock
        attempts=MagicMock()
        attempts.filter.return_value.annotate.return_value.order_by.return_value.values_list.return_value.__getitem__.return_value=[(1,1),(2,1),(3,1)]
        sessions=MagicMock()
        sessions.filter.return_value.order_by.return_value.values_list.return_value.__getitem__.return_value=[]
        with patch.object(instant.MentorBookingAttempt,'objects',attempts),                 patch.object(instant.MentorSession,'objects',sessions),                 patch.object(instant,'monotonic',side_effect=[0,0,40]),                 patch.object(instant,'process_attempt') as process:
            result=instant.process_due_bookings(limit=5,time_budget_seconds=30)
        process.assert_called_once_with(1, expected_generation=1)
        self.assertEqual(result,{'processed':1})


class PickupTests(unittest.TestCase):
    def setUp(self):
        now = django_timezone.now()
        self.session = session = MagicMock(
            founder_id=1, mentor_id=2, booking_snapshot={'revision': 3},
            calendar_snapshot={}, location_type='mlai_space', status='provisioning',
            starts_at=now + timedelta(hours=1), ends_at=now + timedelta(hours=2),
            buffer_before_minutes=0, buffer_after_minutes=0, notification_status='pending',
        )
        session.mentor.user_id = 2
        session.mentor.booking_revision = 3
        self.attempt = row = MagicMock(
            pk=uuid.uuid4(), generation=1, session=session, provider_started=False,
            status='provisioning', created_at=now, next_attempt_at=now, lease_until=None,
            deadline=now + timedelta(minutes=15), cleanup_pending=False,
        )
        manager = self.enterContext(patch.object(instant.MentorBookingAttempt, 'objects'))
        manager.select_related.return_value.get.return_value = row
        manager.select_for_update.return_value.select_related.return_value.get.return_value = row
        profiles = self.enterContext(patch.object(instant.MentorProfile, 'objects'))
        profiles.select_for_update.return_value.select_related.return_value.get.return_value = session.mentor
        self.enterContext(patch.object(instant.transaction, 'atomic', side_effect=nullcontext))
        self.enterContext(patch.object(instant.transaction, 'on_commit', side_effect=lambda f: f()))
        self.enterContext(patch.object(instant, '_lock_users'))
        self.refund = self.enterContext(patch.object(instant, '_refund_charge'))
        self.provider = self.enterContext(patch.object(instant, '_calendars')).return_value
        self.provider.lookup_booking.return_value = None
        self.provider.fetch_busy.return_value = []
        self.provider.calendar_target.return_value = {}
        self.created = {'status': 'created', 'event_id': 'synthetic'}
        self.provider.create_booking.return_value = self.created

    def test_sweep_during_write_and_after_release_cannot_repeat_or_invite(self):
        row = self.attempt

        def create(*args, **kwargs):
            instant.process_attempt(row.pk, expected_generation=row.generation)
            return self.created

        self.provider.create_booking.side_effect = create
        with self.assertLogs('mentoring.booking_timing', 'INFO') as logs:
            worker.run_one(row.pk, 1)
            instant.process_attempt(row.pk, expected_generation=1)
        self.assertEqual(row.status, 'confirmed')
        self.provider.create_booking.assert_called_once()
        self.provider.invite_attendees.assert_not_called()
        self.refund.assert_not_called()
        output = str(logs.output)
        for stage in ('pickup_worker', 'provider_provisioning', 'confirmation'):
            self.assertIn('stage=' + stage, output)
        self.assertNotIn(str(row.pk), output)
        self.assertNotIn('synthetic', output)

    def test_timeout_after_create_obeys_retry_time_and_uses_lookup(self):
        row = self.attempt
        self.provider.create_booking.side_effect = CalendarError('network', uncertain=True)
        worker.run_one(row.pk, 1)
        self.assertEqual(row.status, 'reconciling')
        self.assertEqual(row.session.booking_snapshot['_calendar_create_state'], 'unknown')
        instant.process_attempt(row.pk, expected_generation=row.generation)
        self.provider.lookup_booking.assert_called_once()
        row.next_attempt_at = django_timezone.now()
        self.provider.lookup_booking.return_value = self.created
        instant.process_attempt(row.pk, expected_generation=row.generation)
        self.assertEqual(row.status, 'confirmed')
        self.provider.create_booking.assert_called_once()
        self.refund.assert_not_called()

    def test_cancel_during_create_fences_result_and_refunds_once(self):
        row = self.attempt

        def cancel(*args, **kwargs):
            actor = MagicMock(pk=1)
            instant.cancel_attempt(row.pk, actor)
            instant.cancel_attempt(row.pk, actor)
            return self.created

        self.provider.create_booking.side_effect = cancel
        worker.run_one(row.pk, 1)
        self.assertEqual(row.status, 'cancelled')
        self.assertTrue(row.cleanup_pending)
        self.refund.assert_called_once()
        self.provider.create_booking.assert_called_once()
        self.provider.invite_attendees.assert_not_called()


    def test_known_pending_meet_gets_a_short_lookup_retry_only(self):
        row = self.attempt
        row.session.location_type = 'video'
        self.provider.create_booking.return_value = {'status': 'pending', 'event_id': 'synthetic'}
        before = django_timezone.now()
        worker.run_one(row.pk, 1)
        self.assertEqual(row.status, 'reconciling')
        self.assertLess((row.next_attempt_at - before).total_seconds(), 3)
        self.provider.invite_attendees.assert_not_called()
        self.provider.lookup_booking.return_value = dict(
            self.created, meet_link='https://meet.google.com/abc-defg-hij',
        )
        row.next_attempt_at = django_timezone.now()
        worker.run_one(row.pk, row.generation)
        self.assertEqual(row.status, 'confirmed')
        self.provider.create_booking.assert_called_once()
        self.assertGreaterEqual((row.next_attempt_at - before).total_seconds(), 30)

    def test_idle_poll_misses_commit_and_next_poll_recovers(self):
        row = self.attempt
        with patch.object(worker, 'due', side_effect=[[], [(row.pk, 1)], StopIteration]), \
             patch.object(worker, 'sleep') as sleep, patch.object(worker, 'Path'), \
             patch.object(worker, 'close_old_connections'):
            with self.assertRaises(StopIteration):
                worker.Command().handle()
        sleep.assert_called_once_with(worker.INTERVAL)
        self.assertEqual(row.status, 'confirmed')
        self.provider.create_booking.assert_called_once()
