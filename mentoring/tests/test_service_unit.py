"""Service logic with PointsService and the ORM mocked. No database, no network."""
from datetime import datetime, timedelta, timezone as tz
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, MagicMock, patch
import uuid

from community_chat import arcade_passes
from mentoring import conflicts, google, service
from mentoring.models import MentorSession
from mentoring.service import MentoringError, MentoringService

NOW = datetime(2026, 11, 2, 0, 0, tzinfo=tz.utc)
START = NOW + timedelta(days=3)
SID = uuid.uuid4()


def make_session(status='requested', **kw):
    mentor_user = SimpleNamespace(pk=2, slack_id='UMENTOR', full_name='Mia Mentor')
    founder = SimpleNamespace(pk=1, slack_id='UFOUNDER', full_name='Fi Founder')
    base = dict(
        pk=SID, status=status, mentor_id=7, mentor=SimpleNamespace(pk=7, user=mentor_user, user_id=2, timezone='Australia/Melbourne'),
        founder=founder, founder_id=1, price_roo=40, purchased_points_cost_microroo=10_000_000,
        charge_ledger_entry_id=99 if status == 'accepted' else None, charge_ledger_entry=None,
        release_ledger_entry=None, payout_ledger_entry=None, booking_snapshot={},
        starts_at=START, ends_at=START + timedelta(minutes=30), expires_at=NOW + timedelta(hours=48),
        responded_at=None, completed_at=None, cancelled_at=None, cancelled_by=None,
        location_type='video', meet_link='', calendar_event_id='', meeting_status='pending',
        meeting_error='', meeting_path='', meeting_claimed_at=None,
        buffer_before_minutes=0, buffer_after_minutes=0,
    )
    base.update(kw)
    s = SimpleNamespace(**base)
    s.save = MagicMock()
    return s


class AtomicProbe:
    """Records how the atomic block was left (None means a normal exit = commit)."""
    exit_exc = 'never exited'

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exit_exc = exc_type
        return False


class Base(unittest.TestCase):
    def setUp(self):
        self.points = MagicMock()
        self.passes = MagicMock()
        self.passes.available.return_value = False
        self.passes.redeem.return_value = False
        self.points.refund.return_value = ('refund-ledger', True)
        self.points.award.return_value = ('payout-ledger', True)
        self.points.spend.return_value = ('charge-ledger', True)
        self.points.get_available_microroo.return_value = 100_000_000
        self.account = SimpleNamespace(purchased_topup_balance_microroo=15_000_000)
        self.account_cls = MagicMock()
        self.account_cls.objects.select_for_update.return_value.filter.return_value.first.return_value = self.account
        self.points.roo_to_microroo.side_effect = lambda n: n * 1_000_000
        self.clock = NOW
        self.txn = MagicMock()
        self.txn.on_commit.side_effect = lambda fn: fn()
        self.txn.atomic.return_value = AtomicProbe()
        self.lock_keys = MagicMock()
        for p in (
            patch.object(service, 'PointsService', self.points),
            patch.object(service, 'arcade_passes', self.passes),
            patch.object(service, 'transaction', self.txn),
            patch.object(conflicts, 'preflight', return_value={'busy': []}),
            patch.object(conflicts, 'validate'),
            patch.object(service, '_lock_keys', self.lock_keys),
            patch.object(service, '_lock_users'),
            patch.object(service, '_reserve_session'),
            patch.object(service, '_release_reservations'),
            patch.object(service, 'PointsAccount', self.account_cls),
            patch.object(service.timezone, 'now', side_effect=lambda: self.clock),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.mentor = SimpleNamespace(pk=7, user=SimpleNamespace(pk=2), user_id=2)
        self.actor_mentor = SimpleNamespace(pk=2, slack_id='UMENTOR')
        self.actor_founder = SimpleNamespace(pk=1, slack_id='UFOUNDER')

    def load(self, session):
        for name in ('_load_for_update', '_load_session'):
            p = patch.object(MentoringService, name, return_value=session)
            p.start()
            self.addCleanup(p.stop)


class ArcadeDirectoryTests(unittest.TestCase):
    def test_directory_marks_only_eligible_candidates_and_reads_passes_once(self):
        viewer = SimpleNamespace(pk=1)
        profiles = [
            SimpleNamespace(pk=index, user_id=index, price_roo=price)
            for index, price in enumerate([80, 0, 99, 100, 130], start=1)
        ]
        query = MagicMock()
        query.select_related.return_value = profiles
        with (
            patch.object(MentoringService, 'directory_profiles', return_value=query),
            patch('mentoring.directory_stats.directory_statistics', return_value={p.pk: {} for p in profiles}),
            patch.object(service, 'serialize_mentor', return_value={}),
            patch.object(service.arcade_passes, 'counts', return_value={'mentorship': 1}) as counts,
        ):
            directory = MentoringService.list_mentors(viewer)
        self.assertEqual([item['arcade_pass'] for item in directory], [False, False, True, False, False])
        counts.assert_called_once_with(viewer)


class TransitionTests(Base):
    def test_decline_moves_no_points_because_nothing_was_charged(self):
        s = make_session()
        self.load(s)
        MentoringService.decline(SID, self.actor_mentor)
        self.assertEqual(s.status, 'declined')
        self.points.refund.assert_not_called()
        self.points.spend.assert_not_called()

    def test_only_mentor_can_accept_decline_complete(self):
        for fn in (MentoringService.accept, MentoringService.decline, MentoringService.complete):
            self.load(make_session())
            with self.assertRaises(MentoringError) as ctx:
                fn(SID, self.actor_founder)
            self.assertEqual(ctx.exception.code, 'not_session_mentor')
        self.points.refund.assert_not_called()

    def accept(self, s):
        self.load(s)
        with patch.object(service.MentorSession, 'objects') as objs:
            objs.filter.return_value.exclude.return_value.exists.return_value = False
            return MentoringService.accept(SID, self.actor_mentor)

    def test_accept_charges_the_founder_with_the_charge_key(self):
        s = make_session()
        self.accept(s)
        self.assertEqual(s.status, 'accepted')
        kw = self.points.spend.call_args.kwargs
        self.assertEqual(kw['idempotency_key'], f'mentor_charge:{SID}')
        self.assertEqual(kw['delta'], 40)
        self.assertEqual(kw['user'], s.founder)
        self.assertEqual(kw['source'], 'MANUAL')
        self.assertEqual(kw['reference_type'], 'MENTOR_SESSION')
        self.assertEqual(kw['purchased_delta_microroo'], 15_000_000)
        self.assertEqual(s.purchased_points_cost_microroo, 15_000_000)
        self.assertEqual(s.charge_ledger_entry, 'charge-ledger')
        self.points.refund.assert_not_called()
        self.points.award.assert_not_called()

    def test_accept_of_a_free_session_charges_nothing(self):
        s = make_session(price_roo=0)
        self.accept(s)
        self.assertEqual(s.status, 'accepted')
        self.points.spend.assert_not_called()
        self.assertIsNone(s.charge_ledger_entry)
        self.passes.redeem.assert_not_called()

    def test_arcade_covers_founder_and_preserves_mentor_payout(self):
        s = make_session(price_roo=99, booking_snapshot={'arcade_pass': True})
        self.passes.redeem.return_value = True
        self.accept(s)
        MentoringService.accept(s.pk, self.actor_mentor)
        self.passes.redeem.assert_called_once_with(s.founder, 'mentorship', 99, str(s.pk))
        self.points.spend.assert_not_called()
        self.assertIsNone(s.charge_ledger_entry)
        self.clock = s.ends_at + timedelta(minutes=1)
        MentoringService.complete(s.pk, self.actor_mentor)
        self.assertEqual(self.points.award.call_args.kwargs['user'], s.mentor.user)
        self.assertEqual(self.points.award.call_args.kwargs['delta'], 99)

    def test_one_real_pass_covers_only_one_eligible_charge_until_restored(self):
        win = SimpleNamespace(created_at=NOW, metadata={'pass': {'available': True}}, save=MagicMock())
        first = make_session(price_roo=99, booking_snapshot={'arcade_pass': True})
        second = make_session(pk=uuid.uuid4(), price_roo=10, booking_snapshot={'arcade_pass': True})
        with (
            patch.object(service, 'arcade_passes', arcade_passes),
            patch.object(arcade_passes, '_locked_wins', return_value=[win]),
        ):
            self.accept(first)
            with self.assertRaises(MentoringError) as caught:
                self.accept(second)
            self.assertEqual(caught.exception.code, 'arcade_pass_unavailable')
            self.points.spend.assert_not_called()
            self.load(first)
            MentoringService.cancel(first.pk, self.actor_founder)
            self.points.refund.assert_not_called()
            service._charge_founder(make_session(pk=uuid.uuid4(), price_roo=100))
            self.assertEqual(self.points.spend.call_args.kwargs['delta'], 100)
            self.accept(second)
        self.assertEqual(win.metadata['pass']['reference'], str(second.pk))
        self.points.spend.assert_called_once()

    def test_arcade_cancellation_restores_pass_once_and_no_points(self):
        s = make_session()
        self.passes.redeem.return_value = True
        self.accept(s)
        self.assertTrue(s.booking_snapshot['arcade_pass'])
        MentoringService.cancel(s.pk, self.actor_founder)
        MentoringService.cancel(s.pk, self.actor_founder)
        self.passes.restore.assert_called_once_with(s.founder, 'mentorship', str(s.pk))
        self.points.refund.assert_not_called()

    def test_arcade_unaccepted_request_neither_redeems_nor_restores(self):
        s = make_session(booking_snapshot={'arcade_pass': True})
        self.load(s)
        MentoringService.cancel(s.pk, self.actor_founder)
        self.passes.redeem.assert_not_called()
        self.passes.restore.assert_not_called()

    def test_arcade_missing_at_charge_never_debits_wallet(self):
        s = make_session(booking_snapshot={'arcade_pass': True})
        with self.assertRaises(MentoringError) as caught:
            self.accept(s)
        self.assertEqual(caught.exception.code, 'arcade_pass_unavailable')
        self.assertEqual(s.status, 'requested')
        self.points.spend.assert_not_called()

    def test_accept_fails_cleanly_when_founder_is_now_too_poor(self):
        s = make_session()
        self.points.spend.side_effect = service.InsufficientBalanceError('no')
        with self.assertRaises(MentoringError) as ctx:
            self.accept(s)
        self.assertEqual((ctx.exception.code, ctx.exception.status_code), ('founder_insufficient_points', 409))
        self.assertEqual(s.status, 'requested')
        self.assertIsNotNone(self.txn.atomic.return_value.exit_exc)  # rolled back, nothing saved
        s.save.assert_not_called()

    def test_accept_blocked_by_overlapping_accepted_session(self):
        self.load(make_session())
        with patch.object(service.MentorSession, 'objects') as objs:
            objs.filter.return_value.exclude.return_value.exists.return_value = True
            with self.assertRaises(MentoringError) as ctx:
                MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual(ctx.exception.code, 'slot_unavailable')

    def test_accept_after_48h_charges_nothing_and_reports_expired(self):
        s = make_session()
        self.load(s)
        self.clock = NOW + timedelta(hours=48, seconds=1)
        with self.assertRaises(MentoringError) as ctx:
            MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual(ctx.exception.code, 'request_expired')
        self.assertEqual(s.status, 'expired')
        self.points.refund.assert_not_called()
        self.points.spend.assert_not_called()

    def test_expiry_commits_before_the_error_is_raised(self):
        s = make_session()
        self.load(s)
        probe = self.txn.atomic.return_value
        self.clock = NOW + timedelta(hours=49)
        with self.assertRaises(MentoringError) as ctx:
            MentoringService.decline(SID, self.actor_mentor)
        # the block exited normally (None), so the expiry commits
        self.assertIsNone(probe.exit_exc)
        self.assertEqual(ctx.exception.code, 'request_expired')
        self.assertEqual(ctx.exception.message, 'This request has expired.')
        self.assertEqual(s.status, 'expired')
        self.points.refund.assert_not_called()
        s.save.assert_called()

    def test_cancel_after_accept_refunds_with_release_key_and_exact_split(self):
        for actor in (self.actor_founder, self.actor_mentor):
            self.points.refund.reset_mock()
            s = make_session('accepted', purchased_points_cost_microroo=10_000_000)
            self.load(s)
            MentoringService.cancel(SID, actor)
            self.assertEqual(s.status, 'cancelled')
            self.assertEqual(s.cancelled_by, actor)
            kw = self.points.refund.call_args.kwargs
            self.assertEqual(kw['idempotency_key'], f'mentor_release:{SID}')
            self.assertEqual((kw['delta'], kw['purchased_delta_microroo']), (40, 10_000_000))
            self.assertEqual((kw['source'], kw['reference_type']), ('MANUAL', 'MENTOR_SESSION'))
            self.assertTrue(kw['reverse_lifetime_spent'])
            self.assertEqual(kw['user'], s.founder)

    def test_cancel_before_accept_refunds_nothing(self):
        s = make_session('requested')
        self.load(s)
        MentoringService.cancel(SID, self.actor_founder)
        self.assertEqual(s.status, 'cancelled')
        self.points.refund.assert_not_called()

    def test_cancel_is_refused_once_the_session_has_started(self):
        for status in ('accepted', 'requested'):
            for actor in (self.actor_mentor, self.actor_founder):
                for when in (START, START + timedelta(minutes=1), START + timedelta(hours=5)):
                    self.points.refund.reset_mock()
                    s = make_session(status, expires_at=START + timedelta(days=2))
                    self.load(s)
                    self.clock = when
                    with self.assertRaises(MentoringError) as ctx:
                        MentoringService.cancel(SID, actor)
                    self.assertEqual(ctx.exception.code, 'session_started')
                    self.assertEqual(ctx.exception.status_code, 409)
                    self.assertEqual(s.status, status)
                    self.points.refund.assert_not_called()

    def test_cancel_just_before_the_start_still_refunds(self):
        s = make_session('accepted')
        self.load(s)
        self.clock = START - timedelta(seconds=1)
        MentoringService.cancel(SID, self.actor_founder)
        self.assertEqual(s.status, 'cancelled')
        self.points.refund.assert_called_once()

    def test_cancel_after_completion_is_refused(self):
        s = make_session('completed')
        self.load(s)
        with self.assertRaises(MentoringError) as ctx:
            MentoringService.cancel(SID, self.actor_founder)
        self.assertEqual(ctx.exception.code, 'invalid_state')
        self.points.refund.assert_not_called()

    def test_complete_pays_mentor_with_payout_key(self):
        s = make_session('accepted')
        self.load(s)
        self.clock = s.ends_at
        MentoringService.complete(SID, self.actor_mentor)
        kw = self.points.award.call_args.kwargs
        self.assertEqual(kw['idempotency_key'], f'mentor_payout:{SID}')
        self.assertEqual(kw['delta'], 40)
        self.assertEqual(kw['user'], s.mentor.user)
        self.assertEqual(kw['source'], 'MANUAL')
        self.assertEqual(kw['reference_type'], 'MENTOR_SESSION')
        self.assertEqual(s.status, 'completed')

    def test_mark_done_at_auto_completion_commits_once_and_replays(self):
        s = make_session('accepted')
        self.load(s)
        self.clock = s.ends_at + timedelta(hours=24)
        for _ in range(2):
            result = MentoringService.complete(s.pk, self.actor_mentor)
            self.assertEqual(result.status, 'completed')
            self.assertIsNone(self.txn.atomic.return_value.exit_exc)
        self.points.award.assert_called_once()
        self.assertEqual(result.payout_ledger_entry, 'payout-ledger')

    def test_unready_linked_calendar_stays_pending_on_sweep(self):
        s = make_session('accepted', calendar_event_id='event', calendar_snapshot={'revision': 1})
        self.clock = s.ends_at + timedelta(days=2)
        for state in ({}, {'status': 'attention'}, {'status': 'synced', 'claim': 'pending'},
                      {'status': 'synced', 'checked_at': (self.clock - timedelta(minutes=6)).isoformat()}):
            s.meeting_provisioning = {'calendar_sync': {'checked_at': self.clock.isoformat(), **state}}
            MentoringService._apply_settlement(s)
            self.assertEqual(s.status, 'accepted')
            self.points.award.assert_not_called()

    def test_free_session_completes_without_a_payout(self):
        # PointsService.award refuses a zero delta; a free session must still settle.
        s = make_session('accepted', price_roo=0)
        self.load(s)
        self.clock = s.ends_at
        MentoringService.complete(SID, self.actor_mentor)
        self.points.award.assert_not_called()
        self.assertIsNone(s.payout_ledger_entry)
        self.assertEqual(s.status, 'completed')

    def test_payout_is_not_stamped_with_the_mentors_slack_id(self):
        # The weekly points-admin allowance sums EARN rows by created_by_slack_id.
        s = make_session('accepted')
        self.load(s)
        self.clock = s.ends_at
        MentoringService.complete(SID, self.actor_mentor)
        actor = self.points.award.call_args.kwargs['created_by_slack_id']
        self.assertEqual(actor, 'MENTORING')
        self.assertNotEqual(actor, s.mentor.user.slack_id)

    def test_complete_before_the_session_ends_is_refused(self):
        s = make_session('accepted')
        for when in (NOW, START, s.ends_at - timedelta(seconds=1)):
            self.clock = when
            self.load(s)
            with self.assertRaises(MentoringError) as ctx:
                MentoringService.complete(SID, self.actor_mentor)
            self.assertEqual(ctx.exception.code, 'session_not_ended')
        self.points.award.assert_not_called()
        self.assertEqual(s.status, 'accepted')

    def test_auto_complete_24h_after_end_pays_once_on_read(self):
        s = make_session('accepted')
        self.clock = s.ends_at + timedelta(hours=24)
        MentoringService._apply_settlement(s)
        self.assertEqual(s.status, 'completed')
        self.points.award.assert_called_once()

    def test_auto_complete_of_a_free_session_settles_without_award(self):
        # Regression: the scheduler retried this every tick and failed the whole run.
        s = make_session('accepted', price_roo=0)
        self.clock = s.ends_at + timedelta(hours=24)
        MentoringService._apply_settlement(s)
        self.points.award.assert_not_called()
        self.assertEqual(s.status, 'completed')

    def test_no_auto_complete_before_grace(self):
        s = make_session('accepted')
        self.clock = s.ends_at + timedelta(hours=23)
        MentoringService._apply_settlement(s)
        self.assertEqual(s.status, 'accepted')
        self.points.award.assert_not_called()

    def test_retry_of_finished_action_is_success_without_double_points(self):
        s = make_session('declined')
        self.load(s)
        MentoringService.decline(SID, self.actor_mentor)
        self.points.refund.assert_not_called()

    def test_wrong_state_is_a_409(self):
        self.load(make_session('declined'))
        with self.assertRaises(MentoringError) as ctx:
            MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual(ctx.exception.code, 'invalid_state')
        self.assertEqual(ctx.exception.status_code, 409)

    def test_notification_failure_never_changes_booking_status(self):
        s = make_session('requested')
        with patch.object(service.MentorSession, 'objects') as objs, \
                patch.dict('sys.modules', {'integrations.services.slack': MagicMock(
                    SlackService=MagicMock(send_dm=MagicMock(side_effect=RuntimeError('slack down'))))}):
            objs.select_related.return_value.get.return_value = s
            outcome = MentoringService.notify_mentor(SID)
            self.assertEqual(outcome, 'failed')
            update = objs.filter.return_value.update.call_args.kwargs
        self.assertEqual(set(update), {'notification_status', 'notification_attempted_at'})
        self.assertEqual(s.status, 'requested')

    def _notify(self, send_dm):
        s = make_session('requested')
        slack = MagicMock(SlackService=MagicMock(send_dm=send_dm))
        with patch.object(service.MentorSession, 'objects') as objs, \
                patch.dict('sys.modules', {'integrations.services.slack': slack}):
            objs.select_related.return_value.get.return_value = s
            return MentoringService.notify_mentor(SID), send_dm

    def test_dm_outcomes_are_recorded(self):
        outcome, send = self._notify(MagicMock(return_value=(True, '1.2')))
        self.assertEqual(outcome, 'sent')
        self.assertEqual(send.call_args.args[0], 'UMENTOR')
        self.assertEqual(self._notify(MagicMock(return_value=(False, None)))[0], 'failed')

    def test_staging_503_from_slack_only_sets_notification_status(self):
        from rest_framework.exceptions import APIException

        class StagingUnavailable(APIException):
            status_code = 503
            default_code = 'staging_integration_unavailable'

        outcome, _ = self._notify(MagicMock(side_effect=StagingUnavailable(
            {'code': 'staging_integration_unavailable', 'capability': 'slack'})))
        self.assertEqual(outcome, 'failed')

    def test_staging_blocks_slack_before_constructing_or_calling_client(self):
        from mlai.staging_integrations import StagingIntegrationUnavailable

        send = MagicMock(return_value=(True, '1.2'))
        with patch('mlai.staging_integrations.require_staging_capability',
                   side_effect=StagingIntegrationUnavailable('slack')):
            outcome, _ = self._notify(send)
        self.assertEqual(outcome, 'failed')
        send.assert_not_called()

    def test_mentor_without_slack_is_skipped(self):
        s = make_session('requested')
        s.mentor.user.slack_id = None
        with patch.object(service.MentorSession, 'objects') as objs:
            objs.select_related.return_value.get.return_value = s
            self.assertEqual(MentoringService.notify_mentor(SID), 'skipped')


class FakeSession:
    """Stands in for the model class in request_session."""
    STATUS_REQUESTED, STATUS_ACCEPTED = 'requested', 'accepted'
    ACTIVE_STATUSES = ('requested', 'accepted')
    objects = MagicMock()
    created = []

    def __init__(self, **kw):
        self.__dict__.update(kw)
        self.mentor_id = kw['mentor'].pk
        self.pk = SID
        self.save = MagicMock()
        FakeSession.created.append(self)


class RequestTests(Base):
    def setUp(self):
        super().setUp()
        FakeSession.created = []
        FakeSession.objects = MagicMock()
        FakeSession.objects.select_for_update.return_value.select_related.return_value.filter.return_value.first.return_value = None
        FakeSession.objects.filter.return_value.exists.return_value = False
        FakeSession.objects.select_related.return_value.filter.return_value.first.return_value = None
        self.profile = SimpleNamespace(
            pk=7, user=SimpleNamespace(pk=2, slack_id='UMENTOR'), user_id=2, is_active=True,
            price_roo=40, session_minutes=30, timezone='Australia/Melbourne',
            booking_mode='legacy_request', buffer_before_minutes=0, buffer_after_minutes=0,
            location_type='video', busy_calendar_email='', space_notes='', brief_questions=[],
        )
        self.slot = START
        account = SimpleNamespace(purchased_topup_balance_microroo=15_000_000)
        profile_cls = MagicMock()
        profile_cls.objects.select_for_update.return_value.select_related.return_value.get.return_value = self.profile
        acct_cls = MagicMock()
        acct_cls.objects.select_for_update.return_value.filter.return_value.first.return_value = account
        for p in (
            patch.object(service, 'MentorSession', FakeSession),
            patch.object(service, 'MentorProfile', profile_cls),
            patch.object(service, 'PointsAccount', acct_cls),
            patch.object(MentoringService, '_get_active_mentor', return_value=self.profile),
            patch.object(MentoringService, 'sweep'),
            patch.object(MentoringService, '_free_slots', side_effect=lambda *a, **k: ([self.slot], 'ok')),
            patch.object(MentoringService, 'notify_mentor'),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.founder = SimpleNamespace(pk=1, slack_id='UF')
        self.brief = {'stage': 'idea', 'struggle': 'no users', 'outcome': 'a plan'}

    def call(self, **kw):
        args = dict(
            founder=self.founder, mentor_id=7, starts_at=START.isoformat(),
            brief=self.brief, client_request_id=str(uuid.uuid4()), expected_price=40,
        )
        args.update(kw)
        return MentoringService.request_session(**args)

    def test_request_charges_nothing_and_snapshots_the_price(self):
        session, created = self.call()
        self.assertTrue(created)
        self.points.spend.assert_not_called()
        self.points.refund.assert_not_called()
        self.assertEqual(session.price_roo, 40)
        self.assertFalse(hasattr(session, 'charge_ledger_entry'))
        self.assertEqual(session.expires_at, NOW + timedelta(hours=48))
        self.assertEqual(session.location_type, 'video')
        self.assertEqual(session.location_detail, '')
        self.assertEqual(session.ends_at - session.starts_at, timedelta(minutes=30))
        service.MentoringService.notify_mentor.assert_called_once()
        keys = self.lock_keys.call_args.args
        self.assertIn('mentoring:founder:1', keys)
        self.assertIn('mentoring:mentor:7', keys)

    def test_poor_founder_is_told_early_and_nothing_is_created(self):
        self.points.get_available_microroo.return_value = 39_999_999
        with self.assertRaises(MentoringError) as ctx:
            self.call()
        self.assertEqual((ctx.exception.code, ctx.exception.status_code), ('insufficient_points', 409))
        self.assertEqual(FakeSession.created, [])
        self.points.spend.assert_not_called()
        service.MentoringService.notify_mentor.assert_not_called()

    def test_arcade_request_accepts_empty_wallet_without_using_pass_yet(self):
        self.points.get_available_microroo.return_value = 0
        self.passes.available.return_value = True
        session, created = self.call(require_arcade_pass=True)
        self.assertTrue(created)
        self.assertEqual(session.price_roo, 40)
        self.assertTrue(session.booking_snapshot['arcade_pass'])
        self.passes.available.assert_called_once_with(self.founder, 'mentorship', 40)
        self.passes.redeem.assert_not_called()
        self.points.spend.assert_not_called()

    def test_stale_free_request_cannot_become_paid_request(self):
        with self.assertRaises(MentoringError) as caught:
            self.call(require_arcade_pass=True)
        self.assertEqual(caught.exception.code, 'arcade_pass_unavailable')
        self.assertEqual(FakeSession.created, [])

    def test_exactly_enough_points_passes_the_early_check(self):
        self.points.get_available_microroo.return_value = 40_000_000
        _, created = self.call()
        self.assertTrue(created)

    def test_slot_not_free_is_rejected_before_any_charge(self):
        self.slot = START + timedelta(hours=1)
        with self.assertRaises(MentoringError) as ctx:
            self.call()
        self.assertEqual(ctx.exception.code, 'slot_unavailable')
        self.points.spend.assert_not_called()

    def test_price_changed_is_a_400(self):
        with self.assertRaises(MentoringError) as ctx:
            self.call(expected_price=35)
        self.assertEqual((ctx.exception.code, ctx.exception.status_code), ('price_changed', 400))
        self.points.spend.assert_not_called()

    def test_expected_price_is_required(self):
        for bad in (None, '40', 40.0, True, [40]):
            with self.subTest(bad=bad), self.assertRaises(MentoringError) as ctx:
                self.call(expected_price=bad)
            self.assertEqual((ctx.exception.code, ctx.exception.status_code), ('expected_price_required', 400))
        self.points.spend.assert_not_called()

    def test_mentor_id_must_be_a_real_integer(self):
        for bad in (True, False, '1', 1.0, None, 0, -3):
            with self.subTest(bad=bad), self.assertRaises(MentoringError) as ctx:
                self.call(mentor_id=bad)
            self.assertEqual((ctx.exception.code, ctx.exception.status_code), ('invalid_mentor_id', 400))
        self.points.spend.assert_not_called()

    def test_retry_after_mentor_deactivated_returns_existing_session(self):
        existing = make_session(starts_at=START)
        existing.mentor_id = 7
        FakeSession.objects.select_related.return_value.filter.return_value.first.return_value = existing
        with patch.object(MentoringService, '_get_active_mentor',
                          side_effect=MentoringError('mentor_not_found', 'Mentor not found.', 404)) as get:
            session, created = self.call()
        self.assertFalse(created)
        self.assertIs(session, existing)
        get.assert_not_called()
        self.points.spend.assert_not_called()

    def test_cannot_book_yourself(self):
        with self.assertRaises(MentoringError) as ctx:
            self.call(founder=SimpleNamespace(pk=2, slack_id='U'))
        self.assertEqual(ctx.exception.code, 'own_mentor_profile')

    def test_brief_is_required(self):
        for brief in (None, {}, {'stage': 'x', 'struggle': 'y'}, {'stage': ' ', 'struggle': 'y', 'outcome': 'z'}):
            with self.subTest(brief=brief), self.assertRaises(MentoringError) as ctx:
                self.call(brief=brief)
            self.assertIn(ctx.exception.code, ('invalid_brief', 'invalid_field'))
        self.points.spend.assert_not_called()

    def test_default_questions_keep_the_legacy_fields_and_snapshot_text(self):
        self.call()
        created = FakeSession.created[0]
        self.assertEqual((created.brief_stage, created.brief_struggle, created.brief_outcome, created.brief_link),
                         ('idea', 'no users', 'a plan', ''))
        self.assertEqual([a['id'] for a in created.brief_answers], ['stage', 'struggle', 'outcome', 'link'])
        self.assertEqual(created.brief_answers[0]['question'], 'Where is your startup at?')
        self.assertEqual(created.brief_answers[0]['answer'], 'idea')

    def test_custom_questions_are_snapshotted_with_their_text(self):
        self.profile.brief_questions = [
            {'id': 'a1', 'text': 'What do you sell?', 'required': True},
            {'id': 'b2', 'text': 'Anything else?', 'required': False},
        ]
        self.call(brief={'answers': [{'id': 'a1', 'answer': 'Boats'}]})
        created = FakeSession.created[0]
        self.assertEqual(created.brief_answers, [
            {'id': 'a1', 'question': 'What do you sell?', 'required': True, 'answer': 'Boats'},
            {'id': 'b2', 'question': 'Anything else?', 'required': False, 'answer': ''},
        ])
        self.assertFalse(hasattr(created, 'brief_stage'))  # model default '' applies
        # Editing the mentor's questions later does not touch the stored snapshot.
        self.profile.brief_questions = [{'id': 'a1', 'text': 'Changed?', 'required': True}]
        self.assertEqual(created.brief_answers[0]['question'], 'What do you sell?')

    def test_custom_required_question_must_be_answered_and_is_length_capped(self):
        self.profile.brief_questions = [{'id': 'a1', 'text': 'What do you sell?', 'required': True}]
        for brief in ({'answers': []}, {'answers': [{'id': 'a1', 'answer': '  '}]},
                      {'answers': [{'id': 'a1', 'answer': 'x' * 1001}]}, {'answers': 'no'}):
            with self.subTest(brief=brief), self.assertRaises(MentoringError):
                self.call(brief=brief)
        self.assertEqual(FakeSession.created, [])

    def test_naive_time_and_bad_request_id_rejected(self):
        with self.assertRaises(MentoringError):
            self.call(starts_at='2026-11-05T10:00:00')
        with self.assertRaises(MentoringError):
            self.call(client_request_id='nope')

    def test_replay_returns_existing_without_charging(self):
        existing = make_session(starts_at=START)
        existing.mentor_id = 7
        FakeSession.objects.select_for_update.return_value.select_related.return_value.filter.return_value.first.return_value = existing
        session, created = self.call()
        self.assertFalse(created)
        self.assertIs(session, existing)
        self.points.spend.assert_not_called()

    def test_replay_with_different_time_is_a_conflict(self):
        existing = make_session(starts_at=START + timedelta(days=1))
        existing.mentor_id = 7
        FakeSession.objects.select_for_update.return_value.select_related.return_value.filter.return_value.first.return_value = existing
        with self.assertRaises(MentoringError) as ctx:
            self.call()
        self.assertEqual(ctx.exception.code, 'idempotency_conflict')

    def test_mlai_space_mentor_uses_space_notes_and_founder_cannot_choose(self):
        self.profile.location_type = 'mlai_space'
        self.profile.space_notes = 'Level 2, desk 4'
        session, _ = self.call()
        self.assertEqual((session.location_type, session.location_detail), ('mlai_space', 'Level 2, desk 4'))
        import inspect
        self.assertNotIn('location_type', inspect.signature(MentoringService.request_session).parameters)

    def test_request_still_succeeds_if_notification_raises(self):
        service.MentoringService.notify_mentor.side_effect = RuntimeError('slack 503')
        session, created = self.call()
        self.assertTrue(created)
        self.points.spend.assert_not_called()


class ProfileValidationTests(unittest.TestCase):
    cur = {'location_type': 'video'}

    def bad(self, payload, current=None):
        with self.assertRaises(MentoringError):
            service.validate_profile_update(payload, current or self.cur)

    def test_length_bounds_and_price(self):
        self.bad({'session_minutes': 15})
        self.bad({'session_minutes': 65})
        self.bad({'session_minutes': 33})
        self.bad({'price_roo': 0})
        self.bad({'price_roo': True})
        self.assertEqual(service.validate_profile_update({'session_minutes': 45, 'price_roo': 80}, self.cur),
                         {'session_minutes': 45, 'price_roo': 80})

    def test_length_error_reads_as_a_sentence(self):
        with self.assertRaises(MentoringError) as caught:
            service.validate_profile_update({'session_minutes': 15}, {})
        self.assertEqual(caught.exception.message,
                         'Session length must be a multiple of 5 from 30 to 60 minutes.')

    def test_price_tiers_and_existing_mentor_price(self):
        for price in (10, 20, 30, 50, 80, 130):
            self.assertEqual(service.validate_profile_update({'price_roo':price}, {})['price_roo'], price)
        for price in (1, 35, 40, 60, 1000, 50.0, False):
            self.bad({'price_roo': price})
        self.assertEqual(service.validate_profile_update({'price_roo': 35}, {'price_roo': 35}), {'price_roo': 35})
        self.bad({'price_roo': 40}, {'price_roo': 35})

    def test_existing_mentor_can_keep_a_length_outside_the_limits(self):
        self.assertEqual(service.validate_profile_update({'session_minutes': 15}, {'session_minutes': 15}),
                         {'session_minutes': 15})
        self.bad({'session_minutes': 20}, {'session_minutes': 15})

    def test_location_type_and_no_mentor_supplied_video_link(self):
        self.bad({'location_type': 'either'})
        # Video needs nothing from the mentor now; a stray video_link is ignored.
        self.assertEqual(service.validate_profile_update({'location_type': 'video', 'video_link': 'https://x.example'},
                         {'location_type': 'mlai_space'}), {'location_type': 'video'})

    def test_busy_calendar_email(self):
        self.bad({'busy_calendar_email': 'not-an-email'})
        self.bad({'busy_calendar_email': 5})
        self.assertEqual(service.validate_profile_update({'busy_calendar_email': ' Mia@Gmail.com '}, self.cur),
                         {'busy_calendar_email': 'mia@gmail.com'})
        self.assertEqual(service.validate_profile_update({'busy_calendar_email': ''}, self.cur),
                         {'busy_calendar_email': ''})

    def test_timezone_and_topics(self):
        self.bad({'timezone': 'Mars/Base'})
        self.bad({'topics': ['x'] * 11})

    def test_is_active_cannot_be_set_by_a_mentor(self):
        self.assertEqual(service.validate_profile_update({'is_active': True, 'user': 5}, self.cur), {})

    def test_away_dates_validation(self):
        got = service.validate_away_dates([
            {'from': '2026-12-20', 'to': '2027-01-05'}, {'from': '2026-11-10', 'to': '2026-11-10'}])
        self.assertEqual(got[0], {'from': '2026-11-10', 'to': '2026-11-10'})
        for bad in ('x', [{'from': '2026-12-20'}], [{'from': '2026-12-20', 'to': '2026-12-01'}],
                    [{'from': 'soon', 'to': 'later'}], [{'from': '2026-01-01', 'to': '2028-01-01'}],
                    [{'from': '2026-01-01', 'to': '2026-01-02'}] * 21):
            with self.subTest(bad=bad), self.assertRaises(MentoringError):
                service.validate_away_dates(bad)

    def test_away_dates_flow_through_profile_update_and_slot_rules(self):
        clean = service.validate_profile_update(
            {'away_dates': [{'from': '2026-11-02', 'to': '2026-11-03'}]}, self.cur)
        self.assertEqual(clean['away_dates'], [{'from': '2026-11-02', 'to': '2026-11-03'}])
        from datetime import date
        profile = SimpleNamespace(away_dates=clean['away_dates'] + [{'from': 'junk'}])
        self.assertEqual(service._away_ranges(profile), [(date(2026, 11, 2), date(2026, 11, 3))])

    def test_availability_validation(self):
        ok = service.validate_availability([{'weekday': 1, 'start': '09:00', 'end': '11:00'}])
        self.assertEqual(len(ok), 1)
        for bad in ([{'weekday': 7, 'start': '09:00', 'end': '10:00'}],
                    [{'weekday': 1, 'start': '10:00', 'end': '09:00'}],
                    [{'weekday': 1, 'start': '9am', 'end': '10:00'}],
                    [{'weekday': 1, 'start': '09:00', 'end': '11:00'}, {'weekday': 1, 'start': '10:00', 'end': '12:00'}],
                    'monday'):
            with self.subTest(bad=bad), self.assertRaises(MentoringError):
                service.validate_availability(bad)


class SerializationTests(unittest.TestCase):
    def test_payout_receipt_is_mentor_only_and_requires_matching_earned_entry(self):
        s = make_session('accepted', location_detail='', brief_stage='', brief_struggle='',
                         brief_outcome='', brief_link='', requested_at=NOW)
        mentor = s.mentor.user
        self.assertEqual(service.serialize_session(s, mentor)['payout_status'], 'pending')
        self.assertNotIn('payout_status', service.serialize_session(s, s.founder))
        s.status = 'completed'
        self.assertEqual(service.serialize_session(s, mentor)['payout_status'], 'unverified')
        s.payout_ledger_entry = SimpleNamespace(
            user_id=mentor.pk, idempotency_key=f'mentor_payout:{s.pk}', kind='EARN',
            source='MANUAL', reference_type='MENTOR_SESSION', reference_id=str(s.pk),
            delta_microroo=40_000_000,
        )
        data = service.serialize_session(s, mentor)
        self.assertEqual(data['payout_status'], 'credited')
        self.assertNotIn('mentor_payout', str(data))
        self.assertNotIn('payout_status', service.serialize_session(s, s.founder))
        for field, value in [('user_id', 1), ('kind', 'REFUND'), ('reference_id', 'other'),
                             ('delta_microroo', 1), ('idempotency_key', 'unrelated')]:
            with patch.object(s.payout_ledger_entry, field, value):
                self.assertEqual(service.serialize_session(s, mentor)['payout_status'], 'unverified')
        for state in ('requested', 'cancelled', 'declined', 'expired'):
            s.status = state
            self.assertNotIn('payout_status', service.serialize_session(s, mentor))
        s.status, s.price_roo = 'completed', 0
        self.assertNotIn('payout_status', service.serialize_session(s, mentor))

    def test_meet_link_hidden_from_founder_until_accepted(self):
        s = make_session('requested', location_detail='', location_type='video',
                         meet_link='https://meet.google.com/abc-defg-hij', meeting_status='created',
                         brief_stage='a', brief_struggle='b', brief_outcome='c', brief_link='',
                         requested_at=NOW, mentor_id=7)
        founder = SimpleNamespace(pk=1)
        for viewer in (founder, SimpleNamespace(pk=2)):
            data = service.serialize_session(s, viewer)
            self.assertEqual((data['meet_link'], data['meeting_status']), ('', None))
        s.status = 'accepted'
        for viewer in (founder, SimpleNamespace(pk=2)):
            data = service.serialize_session(s, viewer)
            self.assertEqual(data['meet_link'], 'https://meet.google.com/abc-defg-hij')
            self.assertEqual(data['meeting_status'], 'created')
        for status in ('cancelled', 'declined', 'expired'):
            s.status = status
            self.assertEqual(service.serialize_session(s, founder)['meet_link'], '')
        s.status, s.location_type = 'accepted', 'mlai_space'
        self.assertEqual(service.serialize_session(s, founder)['meet_link'], '')

    def test_stale_pending_meeting_is_reported_failed_without_a_write(self):
        common = dict(location_detail='', brief_stage='a', brief_struggle='b', brief_outcome='c',
                      brief_link='', requested_at=NOW)
        viewer = SimpleNamespace(pk=2)
        with patch.object(service.timezone, 'now', return_value=NOW):
            fresh = make_session('accepted', meeting_claimed_at=NOW - timedelta(seconds=30), **common)
            stale = make_session('accepted', meeting_claimed_at=NOW - timedelta(seconds=121), **common)
            unstamped = make_session('accepted', **common)
            self.assertEqual(service.serialize_session(fresh, viewer)['meeting_status'], 'pending')
            self.assertEqual(service.serialize_session(stale, viewer)['meeting_status'], 'failed')
            self.assertEqual(service.serialize_session(unstamped, viewer)['meeting_status'], 'failed')
        self.assertEqual(stale.meeting_status, 'pending')
        stale.save.assert_not_called()

    def test_no_contact_details_leak(self):
        s = make_session('accepted', location_detail='', location_type='video', brief_stage='a',
                         meet_link='',
                         brief_struggle='b', brief_outcome='c', brief_link='', requested_at=NOW)
        text = str(service.serialize_session(s, SimpleNamespace(pk=1)))
        self.assertNotIn('UMENTOR', text)
        self.assertNotIn('UFOUNDER', text)


class GoogleBase(Base):
    """Meeting creation, retry, cancel and free/busy with the Google client mocked."""

    def setUp(self):
        super().setUp()
        self.g = MagicMock()
        self.g.GoogleError = google.GoogleError
        self.g.is_enabled.return_value = True
        self.g.create_meeting.return_value = {
            'meet_link': 'https://meet.google.com/abc-defg-hij', 'calendar_event_id': 'ev1',
            'path': 'meet_api', 'error': '',
        }
        p = patch.object(service, 'google', self.g)
        p.start()
        self.addCleanup(p.stop)
        self.objs_patch = patch.object(service.MentorSession, 'objects')
        self.objs = self.objs_patch.start()
        self.addCleanup(self.objs_patch.stop)
        self.objs.filter.return_value.exclude.return_value.exists.return_value = False

    def updated(self):
        return self.objs.filter.return_value.update.call_args.kwargs

    def give(self, session):
        self.objs.select_related.return_value.get.return_value = session
        self.objs.filter.return_value.update.return_value = 1


class MeetingTests(GoogleBase):
    def test_meeting_is_created_after_accept_commits(self):
        s = make_session()
        self.give(s)
        self.load(s)
        MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual(s.status, 'accepted')
        self.assertEqual(s.meeting_status, 'pending')
        self.g.create_meeting.assert_called_once_with(s, on_event=ANY)
        self.assertEqual(self.updated(), {
            'meeting_status': 'created', 'meeting_error': '', 'meet_link': 'https://meet.google.com/abc-defg-hij',
            'calendar_event_id': 'ev1', 'meeting_path': 'meet_api',
        })

    def test_meeting_waits_for_commit(self):
        s = make_session()
        self.give(s)
        self.load(s)
        self.txn.on_commit.side_effect = None  # hold the callback: nothing runs before commit
        MentoringService.accept(SID, self.actor_mentor)
        self.g.create_meeting.assert_not_called()
        self.txn.on_commit.call_args.args[0]()
        self.g.create_meeting.assert_called_once()

    def test_fallback_path_is_recorded(self):
        self.g.create_meeting.return_value = {
            'meet_link': 'https://meet.google.com/zzz', 'calendar_event_id': 'ev2',
            'path': 'calendar', 'error': '',
        }
        s = make_session('accepted')
        self.give(s)
        self.assertEqual(MentoringService.create_meeting(SID), 'created')
        self.assertEqual(self.updated()['meeting_path'], 'calendar')

    def test_failure_keeps_the_acceptance(self):
        self.g.create_meeting.side_effect = google.GoogleError('permission')
        s = make_session()
        self.give(s)
        self.load(s)
        MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual(s.status, 'accepted')
        self.points.spend.assert_called_once()
        self.assertEqual(self.updated(), {'meeting_status': 'failed', 'meeting_error': 'permission'})

    def test_unexpected_exception_is_contained(self):
        self.g.create_meeting.side_effect = RuntimeError('boom')
        s = make_session()
        self.give(s)
        self.load(s)
        MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual(s.status, 'accepted')
        self.assertEqual(self.updated()['meeting_status'], 'failed')

    def test_unavailable_when_google_is_off_or_on_staging(self):
        self.g.is_enabled.return_value = False
        s = make_session()
        self.give(s)
        self.load(s)
        MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual((s.status, s.meeting_status), ('accepted', 'unavailable'))
        self.g.create_meeting.assert_not_called()

    def test_in_person_sessions_get_no_meeting(self):
        s = make_session(location_type='mlai_space')
        self.give(s)
        self.load(s)
        MentoringService.accept(SID, self.actor_mentor)
        self.g.create_meeting.assert_not_called()
        self.assertEqual(s.meeting_status, 'pending')

    def test_cancelled_while_creating_removes_the_new_event(self):
        s = make_session('accepted')
        self.give(s)
        self.objs.filter.return_value.update.return_value = 0
        MentoringService.create_meeting(SID)
        self.g.delete_event.assert_called_once_with('ev1')

    def test_retry_after_failure_creates_the_link(self):
        s = make_session('accepted', meeting_status='failed', meeting_error='network')
        self.give(s)
        self.load(s)
        self.assertEqual(MentoringService.retry_meeting(SID, self.actor_mentor), s)
        self.g.create_meeting.assert_called_once()
        self.assertEqual(self.updated()['meeting_status'], 'created')
        claim = self.objs.filter.return_value.update.call_args_list[0].kwargs
        self.assertEqual(claim, {'meeting_status': 'pending', 'meeting_error': '', 'meeting_claimed_at': NOW})

    def test_retry_rules(self):
        self.give(make_session('accepted', meeting_status='failed'))
        s = make_session('accepted', meeting_status='failed')
        self.load(s)
        with self.assertRaises(MentoringError) as ctx:
            MentoringService.retry_meeting(SID, self.actor_founder)
        self.assertEqual(ctx.exception.code, 'not_session_mentor')
        for bad in (make_session('requested'), make_session('accepted', location_type='mlai_space')):
            with patch.object(MentoringService, '_load_session', return_value=bad):
                with self.assertRaises(MentoringError) as ctx:
                    MentoringService.retry_meeting(SID, self.actor_mentor)
                self.assertEqual(ctx.exception.code, 'invalid_state')
        pending = make_session('accepted', meeting_status='pending', meeting_claimed_at=NOW - timedelta(seconds=30))
        with patch.object(MentoringService, '_load_session', return_value=pending):
            with self.assertRaises(MentoringError) as ctx:
                MentoringService.retry_meeting(SID, self.actor_mentor)
            self.assertEqual(ctx.exception.code, 'meeting_pending')
        done = make_session('accepted', meeting_status='created', meet_link='https://meet.google.com/x')
        with patch.object(MentoringService, '_load_session', return_value=done):
            self.assertEqual(MentoringService.retry_meeting(SID, self.actor_mentor), done)
        self.g.create_meeting.assert_not_called()

    def test_fresh_pending_claim_returns_meeting_pending(self):
        s = make_session('accepted', meeting_status='pending',
                         meeting_claimed_at=NOW - timedelta(seconds=service.MEETING_CLAIM_TIMEOUT_SECONDS - 1))
        with patch.object(MentoringService, '_load_session', return_value=s):
            with self.assertRaises(MentoringError) as ctx:
                MentoringService.retry_meeting(SID, self.actor_mentor)
        self.assertEqual(ctx.exception.code, 'meeting_pending')
        self.g.create_meeting.assert_not_called()
        self.objs.filter.return_value.update.assert_not_called()

    def test_stale_pending_claim_is_reclaimed_and_gets_a_link_without_a_second_charge(self):
        s = make_session('accepted', meeting_status='pending',
                         meeting_claimed_at=NOW - timedelta(seconds=service.MEETING_CLAIM_TIMEOUT_SECONDS + 1))
        self.give(s)
        self.load(s)
        MentoringService.retry_meeting(SID, self.actor_mentor)
        claim = self.objs.filter.return_value.update.call_args_list[0].kwargs
        self.assertEqual(claim, {'meeting_status': 'pending', 'meeting_error': '', 'meeting_claimed_at': NOW})
        self.g.create_meeting.assert_called_once()
        self.assertEqual(self.updated()['meeting_status'], 'created')
        self.points.spend.assert_not_called()
        self.points.refund.assert_not_called()

    def test_retry_works_for_a_session_shown_as_failed(self):
        s = make_session('accepted', meeting_status='pending',
                         meeting_claimed_at=NOW - timedelta(seconds=300), location_detail='',
                         brief_stage='a', brief_struggle='b', brief_outcome='c', brief_link='', requested_at=NOW)
        self.give(s)
        self.load(s)
        self.assertEqual(service.serialize_session(s, self.actor_mentor)['meeting_status'], 'failed')
        MentoringService.retry_meeting(SID, self.actor_mentor)
        self.g.create_meeting.assert_called_once()

    def test_pending_claim_without_a_timestamp_counts_as_stale(self):
        s = make_session('accepted', meeting_status='pending')
        self.give(s)
        self.load(s)
        MentoringService.retry_meeting(SID, self.actor_mentor)
        self.g.create_meeting.assert_called_once()

    def test_accept_stamps_the_claim_time(self):
        s = make_session()
        self.give(s)
        self.load(s)
        MentoringService.accept(SID, self.actor_mentor)
        self.assertEqual(s.meeting_claimed_at, NOW)

    def test_event_id_is_persisted_before_google_finishes(self):
        def lost_reply(session, on_event=None):
            on_event('mlaimentorabc')
            raise google.GoogleError('network')
        self.g.create_meeting.side_effect = lost_reply
        s = make_session('accepted')
        self.give(s)
        self.assertEqual(MentoringService.create_meeting(SID), 'failed')
        updates = [c.kwargs for c in self.objs.filter.return_value.update.call_args_list]
        self.assertEqual(updates[0], {'calendar_event_id': 'mlaimentorabc'})
        self.assertEqual(updates[-1], {'meeting_status': 'failed', 'meeting_error': 'network'})

    def test_cancel_deletes_the_event_persisted_by_a_failed_attempt(self):
        s = make_session('accepted', meeting_status='failed', meeting_error='meet_pending',
                         calendar_event_id='mlaimentorabc')
        self.load(s)
        MentoringService.cancel(SID, self.actor_founder)
        self.assertEqual(s.status, 'cancelled')
        self.g.delete_event.assert_called_once_with('mlaimentorabc')

    def test_retry_stays_unavailable_on_staging(self):
        self.g.is_enabled.return_value = False
        s = make_session('accepted', meeting_status='unavailable')
        self.give(s)
        self.load(s)
        MentoringService.retry_meeting(SID, self.actor_mentor)
        self.g.create_meeting.assert_not_called()
        self.assertEqual(self.updated()['meeting_status'], 'unavailable')

    def test_cancel_removes_the_calendar_event_best_effort(self):
        s = make_session('accepted', calendar_event_id='ev1', meet_link='https://meet.google.com/x')
        self.load(s)
        MentoringService.cancel(SID, self.actor_founder)
        self.assertEqual(s.status, 'cancelled')
        self.g.delete_event.assert_called_once_with('ev1')
        # a Google failure changes nothing
        self.g.delete_event.side_effect = google.GoogleError('network')
        s2 = make_session('accepted', calendar_event_id='ev2')
        self.load(s2)
        MentoringService.cancel(SID, self.actor_mentor)
        self.assertEqual(s2.status, 'cancelled')

    def test_cancel_without_a_meeting_calls_nothing(self):
        s = make_session('accepted')
        self.load(s)
        MentoringService.cancel(SID, self.actor_founder)
        self.g.delete_event.assert_not_called()


class BusyTests(GoogleBase):
    DAY = datetime(2026, 11, 9).date()  # a Monday

    def setUp(self):
        super().setUp()
        self.mentor = SimpleNamespace(
            pk=7, user_id=2, booking_revision=1, timezone='UTC', session_minutes=30, away_dates=[], busy_calendar_email='mia@gmail.com',
            buffer_before_minutes=0, buffer_after_minutes=0, minimum_notice_minutes=0,
            booking_horizon_days=30, start_increment_minutes=30,
            availability_rules=MagicMock(all=lambda: [
                SimpleNamespace(weekday=0, start_time=datetime(2026, 1, 1, 9).time(), end_time=datetime(2026, 1, 1, 11).time()),
            ]),
        )
        self.objs.filter.return_value.values_list.return_value = []
        self.g.busy_times.return_value = []
        reader = patch.object(conflicts, 'read', side_effect=lambda profile, start, end: self.g.busy_times(profile.busy_calendar_email, start, end) if profile.busy_calendar_email and self.g.is_enabled() else (_ for _ in ()).throw(google.GoogleError('off')))
        reader.start()
        self.addCleanup(reader.stop)
        rows = patch.object(conflicts.MentorCalendarConnection, 'objects')
        rows.start().filter.return_value.__iter__.return_value = iter([])
        self.addCleanup(rows.stop)
        internal = patch('mentoring.instant_booking._internal_busy', return_value=[])
        internal.start()
        self.addCleanup(internal.stop)
        self.now = datetime(2026, 11, 2, tzinfo=tz.utc)

    def slots(self, **kw):
        return MentoringService._free_slots(self.mentor, self.DAY, self.DAY, now=self.now,
                                            settle_first=False, **kw)

    def hours(self, slots):
        return [s.strftime('%H:%M') for s in slots]

    def test_google_busy_time_is_subtracted(self):
        self.g.busy_times.return_value = [(datetime(2026, 11, 9, 9, 30, tzinfo=tz.utc),
                                           datetime(2026, 11, 9, 10, 30, tzinfo=tz.utc))]
        slots, check = self.slots(with_google=True)
        self.assertEqual((self.hours(slots), check), (['09:00', '10:30'], 'ok'))
        self.assertEqual(self.g.busy_times.call_args.args[0], 'mia@gmail.com')

    def test_freebusy_failure_returns_no_slots(self):
        self.g.busy_times.side_effect = google.GoogleError('calendar_not_shared')
        slots, check = self.slots(with_google=True)
        self.assertEqual((self.hours(slots), check), ([], 'failed'))

    def test_off_without_email_google_or_flag(self):
        self.mentor.busy_calendar_email = ''
        self.assertEqual(self.slots(with_google=True), ([], 'failed'))
        self.mentor.busy_calendar_email = 'mia@gmail.com'
        self.g.is_enabled.return_value = False
        self.assertEqual(self.slots(with_google=True), ([], 'failed'))
        self.g.is_enabled.return_value = True
        self.assertEqual(self.slots(with_google=False)[1], 'off')
        self.g.busy_times.assert_not_called()

    def test_booking_recheck_makes_no_google_call(self):
        MentoringService.free_slots(self.mentor, self.DAY, self.DAY, now=self.now, settle_first=False)
        self.g.busy_times.assert_not_called()

    def test_availability_reports_busy_check(self):
        with patch.object(MentoringService, '_get_active_mentor', return_value=self.mentor), \
                patch.object(MentoringService, 'sweep'):
            self.mentor.price_roo = 40
            data = MentoringService.availability(7, self.DAY, self.DAY)
        self.assertEqual(data['busy_check'], 'ok')


if __name__ == '__main__':
    unittest.main()


class MentorEditTests(unittest.TestCase):
    def setUp(self):
        self.profile = SimpleNamespace(
            bio='Before', location_type='video', session_minutes=30, price_roo=80,
            accepting_bookings=False, meeting_artifact_policy={}, availability_rules=MagicMock(),
            is_active=False, rejected_at=None, paused_at=None,
        )

    def test_paused_profile_cannot_implicitly_reenable_capture(self):
        from mentoring.meeting_policy import REQUIRED_POLICY
        payload = {'accepting_bookings': True, 'meeting_artifact_policy': REQUIRED_POLICY}
        with self.assertRaises(MentoringError) as caught:
            service._profile_changes(self.profile, payload)
        self.assertEqual(caught.exception.code, 'capture_confirmation_required')
        changes = service._profile_changes(self.profile, {**payload, 'confirm_capture': True})
        self.assertEqual(changes['meeting_artifact_policy'], REQUIRED_POLICY)
        self.assertEqual(service._profile_changes(self.profile, {'accepting_bookings': True}),
                         {'accepting_bookings': True})

    def test_full_form_bio_edit_ignores_unchanged_schedule(self):
        window = {'weekday': 0, 'start': '09:00', 'end': '12:00'}
        day, start, end = service.validate_availability([window])[0]
        self.profile.availability_rules.all.return_value = [
            SimpleNamespace(weekday=day, start_time=start, end_time=end)]
        payload = {'availability': [window], 'bio': 'After', 'meeting_artifact_policy': {},
                   'price_roo': 80, 'session_minutes': 30, 'accepting_bookings': False}
        self.assertEqual(service._profile_changes(self.profile, payload), {'bio': 'After'})
        payload.update(price_roo=130, availability=[])
        self.assertEqual(service._profile_changes(self.profile, payload),
                         {'bio': 'After', 'price_roo': 130, 'availability': []})

    def test_used_invite_tracks_owner_state(self):
        self.assertEqual(service._application_state(self.profile), 'submitted')
        self.profile.rejected_at = NOW
        self.assertEqual(service._application_state(self.profile), 'declined')
        self.profile.rejected_at = None
        self.profile.paused_at = NOW
        self.assertEqual(service._application_state(self.profile), 'paused')
        self.profile.is_active = True
        self.assertEqual(service._application_state(self.profile), 'approved')
