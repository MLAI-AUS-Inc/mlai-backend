"""What one press on an article takes, sends and gives back: the real wallet, ledger, dispatch row and run."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from core.actor_ids import preferred_actor_id_for_user
from founder_articles import unwritten
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization
from roo.models import Ledger, PointsAccount
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun

from . import dispatch_outbox, vibe_marketing_views as views
from .article_publication_evidence import original_scope
from .dispatch_models import ContentFactoryDispatchOutbox
from .models import OrganizationContentConfig
from .portable_drafts import PORTABLE_CONSENT
from .reconciliation import _settle_sweep_refunds
from .website_contract import WebsiteAuthorityError
from .website_failure_contract import canonical_bytes


class OneClickBillingFixture:
    """A startup of two founders. One of them presses, the other one pays for the startup."""

    def setUp(self):
        super().setUp()
        self.org = Organization.objects.create(domain='synthetic.example.test', name='Synthetic')
        OrganizationContentConfig.objects.create(organization=self.org)
        User = get_user_model()
        self.requester = User.objects.create_user(email='requester@synthetic.example.test')
        self.payer = User.objects.create_user(email='payer@synthetic.example.test')
        for user in (self.requester, self.payer):
            profile = VibeRaisingProfile.objects.create(user=user, role='founder')
            company = VibeRaisingCompany.objects.create(profile=profile, organization=self.org,
                name='Synthetic', domain=self.org.domain)
            if user == self.requester:
                self.company = company
        self.org.billing_user = self.payer
        self.org.save(update_fields=['billing_user'])
        PointsService.credit_purchased_topup(user=self.payer, delta=20,
            description='Synthetic test funding', idempotency_key='synthetic-funding')
        self.actor = preferred_actor_id_for_user(self.requester)
        self.context = SimpleNamespace(organization=self.org, company=self.company)
        self.request = SimpleNamespace(user=self.requester, data={'expectedCostPoints': 12})

    def payload(self, key='synthetic-article'):
        return {**PORTABLE_CONSENT, 'saved_article': True, 'domain': self.org.domain, 'github_repo': '',
            'client_request_id': key, 'topic': 'Synthetic article', 'expected_cost_points': 12}

    def charge(self, payload):
        # Who may press is tested elsewhere. The wallet, the spend and the dispatch row are real.
        with patch.object(views, '_validate_article_start_admission'):
            return views._charge_roo_points_for_article(self.request, context=self.context, payload=payload)

    def balance(self, user):
        return PointsAccount.objects.get(user=user).balance_microroo

    def spend(self):
        return Ledger.objects.get(idempotency_key='content_factory:charge:synthetic-article')


class OneClickPersistenceTests(OneClickBillingFixture, TestCase):
    def assert_quote_rejected_without_new_work(self, *, spends=0):
        _, _, _, error = self.charge(self.payload())
        self.assertEqual(error.status_code, 409)
        self.assertEqual(error.data['code'], 'roo_points_quote_changed')
        self.assertEqual(error.data['costPoints'], 12)
        self.assertEqual(self.balance(self.payer), 20_000_000)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), spends)
        self.assertFalse(ContentFactoryDispatchOutbox.objects.exists())

    def test_missing_or_invalid_article_quote_is_rejected_before_new_work(self):
        for data in ({}, {'expectedCostPoints': None}, {'expected_cost_points': None},
                {'expectedCostPoints': True}, {'expectedCostPoints': '12'},
                {'expectedCostPoints': 12.0}, {'expectedCostPoints': 0}):
            with self.subTest(data=data):
                self.request.data = data
                # The payload's price is not the caller's confirmed quote.
                self.assert_quote_rejected_without_new_work()

    def test_fabricated_request_id_without_original_payment_cannot_bypass_quote(self):
        self.request.data = {'clientRequestId': 'synthetic-article'}
        self.assert_quote_rejected_without_new_work()

    def test_original_debit_from_another_payer_cannot_bypass_missing_quote(self):
        PointsService.credit_purchased_topup(user=self.requester, delta=20,
            description='Synthetic other wallet', idempotency_key='other-wallet-funding')
        PointsService.spend(user=self.requester, delta=6, source='CONTENT_FACTORY',
            description='Other payer article', created_by_slack_id=self.actor,
            idempotency_key='content_factory:charge:synthetic-article',
            reference_type='CONTENT_FACTORY', reference_id='synthetic-article')
        self.request.data = {}
        self.assert_quote_rejected_without_new_work(spends=1)
        self.assertEqual(self.balance(self.requester), 14_000_000)

    def test_other_company_debit_cannot_supply_omitted_quote_consent(self):
        from .models import ContentFactoryJob
        original, _ = PointsService.spend(user=self.payer, delta=6, source='CONTENT_FACTORY',
            description='Other company article', created_by_slack_id=self.actor,
            idempotency_key='content_factory:charge:synthetic-article',
            reference_type='CONTENT_FACTORY', reference_id='synthetic-article')
        ContentFactoryJob.objects.create(job_id='other-company-proof', domain='other.example.test',
            client_request_id='synthetic-article', billing_ledger=original, billing_amount=6)
        self.request.data = {}
        _, _, _, error = self.charge(self.payload())
        self.assertEqual((error.status_code, error.data['code']), (409, 'roo_points_quote_changed'))
        self.assertEqual(self.balance(self.payer), 14_000_000)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertFalse(ContentFactoryDispatchOutbox.objects.exists())

    def test_omitted_quote_retry_reuses_original_six_point_debit_once(self):
        original, _ = PointsService.spend(user=self.payer, delta=6, source='CONTENT_FACTORY',
            description='Previously confirmed article', created_by_slack_id=self.actor,
            idempotency_key='content_factory:charge:synthetic-article',
            reference_type='CONTENT_FACTORY', reference_id='synthetic-article')
        from .models import ContentFactoryJob
        ContentFactoryJob.objects.create(job_id='original-six-point-article', domain=self.org.domain,
            client_request_id='synthetic-article', billing_ledger=original, billing_amount=6, billing_status='charged')
        self.request.data = {}
        for _ in range(2):
            payload = {**self.payload(), 'expected_cost_points': 6}
            payer, ledger, _, error = self.charge(payload)
            self.assertIsNone(error)
            self.assertEqual((payer.pk, ledger.pk), (self.payer.pk, original.pk))
        self.assertEqual(self.balance(self.payer), 14_000_000)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertEqual(ContentFactoryDispatchOutbox.objects.count(), 1)
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual(row.payload['request']['roo_points_cost'], 6)
        self.assertEqual(row.payload['billing_user_id'], str(self.payer.pk))

    def test_stale_article_quote_is_rejected_before_debit_or_dispatch(self):
        self.request.data = {'expectedCostPoints': 6}
        _, _, _, error = self.charge(self.payload())
        self.assertEqual(error.status_code, 409)
        self.assertEqual(error.data['code'], 'roo_points_quote_changed')
        self.assertEqual(error.data['costPoints'], 12)
        self.assertEqual(self.balance(self.payer), 20_000_000)
        self.assertFalse(Ledger.objects.filter(kind='SPEND').exists())
        self.assertFalse(ContentFactoryDispatchOutbox.objects.exists())

    def test_legacy_six_point_charge_is_reused_after_the_current_price_increases(self):
        original, _ = PointsService.spend(user=self.payer, delta=6, source='CONTENT_FACTORY',
            description='Previously confirmed article', created_by_slack_id=self.actor,
            idempotency_key='content_factory:charge:synthetic-article',
            reference_type='CONTENT_FACTORY', reference_id='synthetic-article')
        from .models import ContentFactoryJob
        ContentFactoryJob.objects.create(job_id='legacy-six-point-source', domain=self.org.domain,
            client_request_id='synthetic-article', billing_ledger=original, billing_amount=6, billing_status='charged')
        self.request.data = {'expectedCostPoints': 6}
        payload = {**self.payload(), 'expected_cost_points': 6}
        payer, ledger, _, error = self.charge(payload)
        self.assertIsNone(error)
        self.assertEqual((payer.pk, ledger.pk), (self.payer.pk, original.pk))
        self.assertEqual(self.balance(self.payer), 14_000_000)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual(row.payload['request']['roo_points_cost'], 6)
        self.assertEqual(row.payload['billing_user_id'], str(self.payer.pk))

    def test_repeated_start_commits_one_spend_and_one_original_payer_outbox(self):
        first = self.payload()
        payer, ledger, _, error = self.charge(first)
        self.assertIsNone(error)
        _, repeated_ledger, _, error = self.charge(self.payload())
        self.assertIsNone(error)
        self.assertEqual(ledger.pk, repeated_ledger.pk)
        self.assertEqual(ledger.delta_microroo, -12_000_000)
        self.assertEqual(payer.pk, self.payer.pk)
        self.assertEqual(self.balance(self.payer), 8_000_000)
        self.assertFalse(Ledger.objects.filter(user=self.requester, kind='SPEND').exists())
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual(row.payload['billing_user_id'], str(self.payer.pk))
        self.assertEqual(row.payload['request']['roo_points_requested_by_user_id'], self.requester.pk)
        self.assertEqual(ledger.created_by_slack_id, self.actor)

    def test_outbox_insert_failure_rolls_back_the_real_spend_and_wallet(self):
        original = dispatch_outbox.reserve_dispatch
        def insert_then_fail(**kwargs):
            original(**kwargs)
            raise RuntimeError('Synthetic outbox persistence failure')
        with patch.object(dispatch_outbox, 'reserve_dispatch', side_effect=insert_then_fail):
            with self.assertRaisesRegex(RuntimeError, 'persistence failure'):
                self.charge(self.payload())
        self.assertEqual(self.balance(self.payer), 20_000_000)
        self.assertFalse(Ledger.objects.filter(kind='SPEND').exists())
        self.assertFalse(ContentFactoryDispatchOutbox.objects.exists())
        for _ in range(2):
            payer, ledger, _, error = self.charge(self.payload())
            self.assertIsNone(error)
            self.assertEqual((payer.pk, ledger.user_id), (self.payer.pk, self.payer.pk))
        self.assertEqual(self.balance(self.payer), 8_000_000)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertFalse(Ledger.objects.filter(user=self.requester, kind='SPEND').exists())
        self.assertEqual(ContentFactoryDispatchOutbox.objects.count(), 1)

    def test_repeated_start_after_company_payer_change_returns_typed_conflict(self):
        original_payload = self.payload()
        self.charge(original_payload)
        self.org.billing_user = None
        self.org.save(update_fields=['billing_user'])
        _, _, _, error = self.charge(self.payload())
        self.assertEqual(error.status_code, 409)
        self.assertEqual(error.data['code'], 'content_factory_billing_key_conflict')
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertEqual(self.balance(self.payer), 8_000_000)
        self.assertFalse(Ledger.objects.filter(user=self.requester).exists())
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual(row.payload['billing_user_id'], str(self.payer.pk))
        self.assertEqual(row.payload['request']['roo_points_requested_by_user_id'], self.requester.pk)

    def test_conflicting_article_key_cannot_reuse_a_charge_or_outbox(self):
        self.charge(self.payload())
        drift = self.payload()
        drift['topic'] = 'A different article'
        _, _, _, error = self.charge(drift)
        self.assertEqual(error.status_code, 409)
        self.assertEqual(error.data['code'], 'dispatch_key_conflict')
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertEqual(ContentFactoryDispatchOutbox.objects.count(), 1)
        self.assertEqual(self.balance(self.payer), 8_000_000)

    def test_lost_delivery_lookup_binds_once_without_dispatching_or_charging_again(self):
        payload = self.payload()
        self.charge(payload)
        ContentFactoryRun.objects.create(run_id=payload['client_request_id'], organization=self.org,
            domain=self.org.domain, workflow='article_generation', status='queued', run_request=payload)
        now = timezone.now() + timedelta(minutes=1)
        with patch.object(views, '_content_factory_remote_config', return_value={'enabled': True, 'base_url': 'https://worker.invalid'}), \
                patch.object(views, '_lookup_content_factory_dispatch_by_key', return_value=('started', {'run_id': 'actual-worker-child'})), \
                patch('integrations.http_client.post') as post:
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=now)['delivered'], 1)
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=now)['processed'], 0)
        post.assert_not_called()
        self.assertEqual(ContentFactoryRun.objects.count(), 1)
        self.assertEqual(ContentFactoryRun.objects.get().run_id, 'actual-worker-child')
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual(row.state, 'delivered')
        self.assertEqual(row.attempts, 1)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)

    def test_rejected_outbox_retries_failed_refund_without_another_delivery(self):
        self.charge(self.payload())
        now = timezone.now() + timedelta(minutes=1)
        with patch.object(dispatch_outbox, '_deliver', return_value=('failed', 'dispatch_rejected', '')) as deliver, \
                patch('integrations.services.article_generation.refund_content_factory_request_for_user', side_effect=RuntimeError('Synthetic ledger unavailable')):
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=now)['pending'], 1)
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual(row.state, 'refund_pending')
        self.assertEqual(row.attempts, 1)
        with patch.object(dispatch_outbox, '_deliver') as retry_delivery:
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=row.next_attempt_at + timedelta(seconds=1))['failed'], 1)
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=now + timedelta(days=1))['processed'], 0)
        retry_delivery.assert_not_called()
        deliver.assert_called_once()
        self.assertEqual(Ledger.objects.filter(kind='REFUND').count(), 1)
        self.assertEqual(self.balance(self.payer), 20_000_000)
        row.refresh_from_db()
        original_outbox = (row.pk, row.state, row.attempts, deepcopy(row.payload))
        # The shared financial guard rejects the refunded debit before the
        # outbox's later dispatch_already_refunded exception can be reached.
        with patch.object(dispatch_outbox, 'reserve_dispatch') as reserve, \
                patch.object(dispatch_outbox, '_deliver') as redelivery:
            for _ in range(2):
                payer, ledger, amount, denied = self.charge(self.payload())
                self.assertEqual((payer, ledger, amount), (None, None, None))
                self.assertEqual(denied.status_code, 409)
                self.assertEqual(denied.data['code'], 'content_factory_billing_key_conflict')
        reserve.assert_not_called()
        redelivery.assert_not_called()
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertEqual(Ledger.objects.filter(kind='REFUND').count(), 1)
        self.assertEqual(self.balance(self.payer), 20_000_000)
        row.refresh_from_db()
        self.assertEqual((row.pk, row.state, row.attempts, row.payload), original_outbox)

    def test_late_outbox_lookup_preserves_a_completed_run_without_refund(self):
        payload = self.payload()
        self.charge(payload)
        run = ContentFactoryRun.objects.create(run_id='completed-child', organization=self.org,
            domain=self.org.domain, workflow='article_generation', status='completed', run_request=payload,
            result={'draft': 'Retained reviewed article'})
        with patch.object(views, '_content_factory_remote_config', return_value={'enabled': True, 'base_url': 'https://worker.invalid'}), \
                patch.object(views, '_lookup_content_factory_dispatch_by_key', return_value=('started', {'run_id': run.run_id})), \
                patch('integrations.http_client.post') as post:
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=timezone.now() + timedelta(minutes=1))['delivered'], 1)
        post.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, 'completed')
        self.assertEqual(run.result['draft'], 'Retained reviewed article')
        self.assertEqual(ContentFactoryDispatchOutbox.objects.get().state, 'delivered')
        self.assertFalse(Ledger.objects.filter(kind='REFUND').exists())
        self.assertEqual(self.balance(self.payer), 8_000_000)

    def test_deferred_refund_retries_original_spend_and_preserves_newer_result(self):
        payload = self.payload()
        self.charge(payload)
        run = ContentFactoryRun.objects.create(run_id='failed-child', organization=self.org,
            domain=self.org.domain, workflow='article_generation', status='failed', run_request={**payload,
                'dispatch_pending_resolution': False, 'pending_billing_refund': {
                    'charged_user_id': self.payer.pk, 'actor_id': self.actor,
                    'article_request': deepcopy(payload), 'kind': 'article_generation'}},
            result={'reconciliation_refund_pending': True, 'original_receipt': 'retained'})
        with patch.object(views, '_refund_roo_points_for_article_start', side_effect=RuntimeError('Synthetic ledger unavailable')):
            views._process_pending_dispatch_refund(run)
        run.refresh_from_db()
        self.assertTrue(run.result['reconciliation_refund_pending'])
        self.assertFalse(run.result.get('dispatch_refund_processed'))
        original = views._refund_roo_points_for_article_start
        def refund_then_advance(**kwargs):
            ledger = original(**kwargs)
            ContentFactoryRun.objects.filter(pk=run.pk).update(status='cancelled',
                result={'original_receipt': 'retained', 'newer_receipt': 'kept', 'reconciliation_refund_pending': True})
            return ledger
        with patch.object(views, '_refund_roo_points_for_article_start', side_effect=refund_then_advance) as refund:
            _settle_sweep_refunds(limit=10)
            _settle_sweep_refunds(limit=10)
        refund.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.status, 'cancelled')
        self.assertEqual(run.result['newer_receipt'], 'kept')
        self.assertTrue(run.result['dispatch_refund_processed'])
        self.assertFalse(run.result['reconciliation_refund_pending'])
        self.assertEqual(run.run_request['roo_points_requested_by_user_id'], self.requester.pk)
        self.assertEqual(run.run_request['roo_points_billing_user_id'], self.payer.pk)
        self.assertEqual(Ledger.objects.filter(kind='REFUND').count(), 1)
        self.assertEqual(self.balance(self.payer), 20_000_000)

    @contextmanager
    def worker(self, *, known, status=202, body=None):
        """The writer: what it knows about a start that is asked for by its key, and what it answers to a new one."""
        answer = SimpleNamespace(status_code=status, json=lambda: body or {})
        with patch.object(views, '_content_factory_remote_config', return_value={'enabled': True, 'base_url': 'https://worker.invalid'}), \
                patch.object(views, '_content_factory_headers', return_value={}), \
                patch.object(views, '_lookup_content_factory_dispatch_by_key', return_value=(known, {})), \
                patch('integrations.http_client.post', return_value=answer) as post:
            yield post

    def test_a_saved_start_is_sent_once_with_what_was_asked_and_paid(self):
        self.charge(self.payload())
        row = ContentFactoryDispatchOutbox.objects.get()
        original = deepcopy(row.payload)
        with self.worker(known='not_received', body={'run_id': 'only-child'}) as post:
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=timezone.now() + timedelta(minutes=1))['delivered'], 1)
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=timezone.now() + timedelta(days=1))['processed'], 0)
        post.assert_called_once()
        self.assertEqual(post.call_args.args, ('https://worker.invalid/api/runs/article',))
        self.assertEqual(post.call_args.kwargs['json'], original['request'])
        row.refresh_from_db()
        self.assertEqual((row.state, row.run_id, row.attempts, row.payload), ('delivered', 'only-child', 1, original))
        run = ContentFactoryRun.objects.get()
        self.assertEqual((run.run_id, run.workflow, run.github_repo), ('only-child', 'article_generation', ''))
        self.assertIs(run.run_request['saved_article'], True)
        self.assertEqual(self.balance(self.payer), 8_000_000)

    def test_a_start_without_a_clear_answer_is_sent_five_times_and_then_only_asked_about(self):
        self.charge(self.payload())
        row = ContentFactoryDispatchOutbox.objects.get()
        with self.worker(known='unknown', status=503) as post:
            for _ in range(dispatch_outbox.MAX_ATTEMPTS + 2):
                row.refresh_from_db()
                dispatch_outbox.process_dispatch_outbox(now=row.next_attempt_at + timedelta(seconds=1))
        self.assertEqual(post.call_count, dispatch_outbox.MAX_ATTEMPTS)
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts), ('awaiting_resolution', dispatch_outbox.MAX_ATTEMPTS))
        self.assertFalse(ContentFactoryRun.objects.exists())
        self.assertEqual(self.balance(self.payer), 8_000_000)
        # Only the writer's word that it never got this start gives the points back.
        with self.worker(known='not_received') as post:
            self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=row.next_attempt_at + timedelta(seconds=1))['failed'], 1)
        post.assert_not_called()
        self.assertEqual(self.balance(self.payer), 20_000_000)

    def test_a_start_that_still_waits_from_the_older_website_setup_is_never_sent(self):
        self.charge(self.payload())
        row = ContentFactoryDispatchOutbox.objects.get()
        for name in ('delivery_mode', 'delivery_mode_confirmed', 'delivery_mode_explicit', 'saved_article'):
            row.payload['request'].pop(name)
        row.save(update_fields=['payload'])
        for known, state, balance in (('unknown', 'awaiting_resolution', 8_000_000), ('not_received', 'failed', 20_000_000)):
            row.refresh_from_db()
            with self.subTest(known=known), self.worker(known=known) as post:
                dispatch_outbox.process_dispatch_outbox(now=row.next_attempt_at + timedelta(seconds=1))
                post.assert_not_called()
                row.refresh_from_db()
                self.assertEqual((row.state, self.balance(self.payer)), (state, balance))
        self.assertFalse(ContentFactoryRun.objects.exists())

    def paid_run(self, *, status='failed', **result):
        payload = self.payload()
        self.charge(payload)
        return ContentFactoryRun.objects.create(run_id='original-paid-source', organization=self.org,
            domain=self.org.domain, workflow='article_generation', status=status, run_request=payload, result=result)

    def test_an_article_that_is_not_written_pays_back_who_paid_also_after_the_startup_changed_its_payer(self):
        run = self.paid_run(self_heal_v1={'last_action': 'stop'})
        self.org.billing_user = None
        self.org.save(update_fields=['billing_user'])
        self.assertEqual([unwritten.close(run), unwritten.close(run)], [True, False])
        refund = Ledger.objects.get(kind='REFUND')
        self.assertEqual((refund.user_id, refund.refund_of_id, refund.created_by_slack_id),
            (self.payer.pk, self.spend().pk, self.actor))
        self.assertEqual(self.balance(self.payer), 20_000_000)
        self.assertFalse(Ledger.objects.filter(user=self.requester).exists())
        run.refresh_from_db()
        self.assertEqual(run.run_request['roo_points_billing_status'], 'refunded')

    def test_a_payment_that_does_not_fit_its_run_is_never_paid_back_to_anybody(self):
        run = self.paid_run()
        foreign_org = Organization.objects.create(domain='foreign.synthetic.example.test', name='Foreign synthetic')
        foreign = get_user_model().objects.create_user(email='foreign@synthetic.example.test')
        PointsService.credit_purchased_topup(user=foreign, delta=10, description='Synthetic funding', idempotency_key='foreign-funding')
        ledger, _ = PointsService.spend(user=foreign, delta=6, source='CONTENT_FACTORY', description='Synthetic foreign draft',
            created_by_slack_id='synthetic', idempotency_key='content_factory:charge:foreign-key',
            reference_type='CONTENT_FACTORY', reference_id='foreign-key')
        ContentFactoryRun.objects.create(run_id='foreign-source', organization=foreign_org, domain=foreign_org.domain,
            workflow='article_generation', status='failed',
            run_request={'client_request_id': 'foreign-key', 'roo_points_ledger_id': str(ledger.pk)})
        paid = dict(run.run_request)
        for wrong in ({'roo_points_billing_user_id': self.requester.pk}, {'roo_points_ledger_id': str(ledger.pk)},
                {'roo_points_ledger_id': str(ledger.pk), 'client_request_id': 'foreign-key', 'roo_points_billing_user_id': foreign.pk},
                {'roo_points_ledger_id': None, 'client_request_id': 'unknown-charge'}):
            with self.subTest(wrong=wrong):
                run.run_request, run.result = {**paid, **wrong}, {'self_heal_v1': {'last_action': 'stop'}}
                run.save(update_fields=['run_request', 'result'])
                self.assertTrue(unwritten.close(run))
                _settle_sweep_refunds(limit=10)
                run.refresh_from_db()
                self.assertTrue(run.result['reconciliation_refund_pending'])
                self.assertEqual(run.result['article_terminal_refund']['status'], 'pending')
                self.assertFalse(Ledger.objects.filter(kind='REFUND').exists())
                self.assertEqual((self.balance(self.payer), self.balance(foreign)), (8_000_000, 4_000_000))

    def stop_receipt(self, run, *, delivered=False):
        """The writer's word that a run stopped, and whether a draft was there by then."""
        receipt = {'version': 1, 'purpose': 'article_cancellation', 'run_id': run.run_id, 'goal_id': None,
            'scope': original_scope(run), 'generation': 0, 'state_version': 1, 'outcome': 'no_article_effect',
            'cancelled': True, 'delivered_value': delivered,
            'watermark': {'operation_id': None, 'attempt': None, 'cancelled': True}}
        receipt['receipt_id'] = sha256(canonical_bytes(receipt)).hexdigest()
        return {'article_cancellation_v1': receipt}

    def test_a_stopped_article_is_paid_back_exactly_once_at_the_price_that_was_paid(self):
        run = self.paid_run(status='running')
        stop = self.stop_receipt(run)
        views._cancel_local_article_run(run=run, organization=self.org, remote_data=stop)
        run.refresh_from_db()
        self.assertTrue(run.result['reconciliation_refund_pending'])
        # The ledger can fail after the stop is saved; a later sweep tries again.
        with patch('roo.services.PointsService.refund', side_effect=RuntimeError('Synthetic ledger unavailable')):
            _settle_sweep_refunds(limit=10)
        run.refresh_from_db()
        self.assertTrue(run.result['reconciliation_refund_pending'])
        with patch('content_factory.billing.get_content_factory_article_cost_points', return_value=99):
            _settle_sweep_refunds(limit=10)
        run.refresh_from_db()
        views._cancel_local_article_run(run=run, organization=self.org, remote_data=stop)
        _settle_sweep_refunds(limit=10)
        run.refresh_from_db()
        self.assertFalse(run.result['reconciliation_refund_pending'])
        self.assertEqual(run.result['article_terminal_refund']['status'], 'refunded')
        refund = Ledger.objects.get(kind='REFUND')
        self.assertEqual((refund.user_id, refund.delta_microroo), (self.payer.pk, 12_000_000))
        self.assertEqual(refund.idempotency_key, 'content_factory:refund:synthetic-article')
        self.assertEqual(self.balance(self.payer), 20_000_000)

    def test_stopping_an_article_whose_draft_was_there_keeps_the_draft_and_the_charge(self):
        run = self.paid_run(status='running', content_package={'content_packaged': True})
        views._cancel_local_article_run(run=run, organization=self.org, remote_data=self.stop_receipt(run, delivered=True))
        _settle_sweep_refunds(limit=10)
        run.refresh_from_db()
        self.assertTrue(run.result['content_package']['content_packaged'])
        self.assertFalse(Ledger.objects.filter(kind='REFUND').exists())
        self.assertEqual(self.balance(self.payer), 8_000_000)

    def test_paid_refund_without_original_spend_is_retryable_and_free_refund_is_empty(self):
        from integrations.services.article_generation import ArticleGenerationError, refund_content_factory_request_for_user
        kwargs = dict(user=self.payer, actor_id=self.actor, resolved_domain=self.org.domain, reason='Queue refused')
        with self.assertRaises(ArticleGenerationError):
            refund_content_factory_request_for_user(article_request={'client_request_id': 'missing-paid',
                'roo_points_cost': 6, 'roo_points_billing_status': 'charged'}, **kwargs)
        self.assertIsNone(refund_content_factory_request_for_user(article_request={'client_request_id': 'free-setup',
            'roo_points_cost': 0, 'roo_points_billing_status': 'free'}, **kwargs))
        self.assertFalse(Ledger.objects.filter(kind='REFUND').exists())


class MCPResearchPersistenceTests(OneClickBillingFixture, TestCase):
    """Research retries exercise the actual wallet, ledger and original outbox."""

    def setUp(self):
        super().setUp()
        self.request.data = {}  # Research retains omitted-quote compatibility.
        PointsService.credit_purchased_topup(user=self.requester, delta=20,
            description='Synthetic research funding', idempotency_key='research-funding')

    def research_payload(self):
        return {'domain': self.org.domain, 'client_request_id': 'synthetic-research',
            'requested_topic_count': 3, 'custom_topic_title': 'Original topic',
            'expected_cost_points': 3, 'mcp_company_id': str(self.company.pk),
            'mcp_request_hash': 'a' * 64}

    def research_charge(self, payload):
        with patch.object(views, 'get_content_factory_research_cost_points', return_value=3), \
                patch('integrations.services.article_generation.get_content_factory_research_cost_points', return_value=3):
            return views._charge_roo_points_for_content_island_topic_generation(
                self.request, context=self.context, payload=payload)

    def test_repeated_research_commits_one_real_spend_and_original_input_receipt(self):
        for _ in range(2):
            payer, _, error = self.research_charge(self.research_payload())
            self.assertIsNone(error)
            self.assertEqual(payer.pk, self.requester.pk)
        self.assertEqual(self.balance(self.requester), 17_000_000)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual((row.payload['endpoint'], row.payload['workflow']), ('discovery', 'auto_discovery'))
        self.assertEqual(row.payload['billing_user_id'], str(self.requester.pk))
        self.assertEqual(row.payload['request']['custom_topic_title'], 'Original topic')
        self.assertEqual(row.payload['request']['mcp_company_id'], str(self.company.pk))

    def test_research_receipt_failure_rolls_back_wallet_and_inserted_outbox(self):
        original = dispatch_outbox.reserve_dispatch
        def insert_then_fail(**kwargs):
            original(**kwargs)
            raise RuntimeError('Synthetic research receipt failure')
        with patch.object(dispatch_outbox, 'reserve_dispatch', side_effect=insert_then_fail):
            with self.assertRaisesRegex(RuntimeError, 'receipt failure'):
                self.research_charge(self.research_payload())
        self.assertEqual(self.balance(self.requester), 20_000_000)
        self.assertFalse(Ledger.objects.filter(kind='SPEND').exists())
        self.assertFalse(ContentFactoryDispatchOutbox.objects.exists())

    def test_research_retry_cannot_change_saved_inputs_or_debit_again(self):
        self.research_charge(self.research_payload())
        changed = {**self.research_payload(), 'custom_topic_title': 'Changed topic', 'mcp_request_hash': 'b' * 64}
        with self.assertRaises(WebsiteAuthorityError) as error:
            self.research_charge(changed)
        self.assertEqual(error.exception.code, 'dispatch_key_conflict')
        self.assertEqual(self.balance(self.requester), 17_000_000)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertEqual(ContentFactoryDispatchOutbox.objects.get().payload['request']['custom_topic_title'], 'Original topic')

    def test_research_refund_restores_original_spend_once_after_price_changes(self):
        self.research_charge(self.research_payload())
        row = ContentFactoryDispatchOutbox.objects.get()
        with patch('integrations.services.article_generation.get_content_factory_research_cost_points', return_value=0) as price:
            dispatch_outbox.refund_dispatch(row, reason='Synthetic refusal')
            dispatch_outbox.refund_dispatch(row, reason='Synthetic repeated refusal')
        price.assert_not_called()
        self.assertEqual(self.balance(self.requester), 20_000_000)
        self.assertEqual(Ledger.objects.filter(kind='REFUND').count(), 1)
        self.assertEqual(Ledger.objects.get(kind='REFUND').delta_microroo, 3_000_000)


class OneClickTransactionTests(OneClickBillingFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        if connection.vendor != 'postgresql':
            self.skipTest('Real row-lock guarantees require PostgreSQL')

    def test_parallel_repeated_start_commits_one_spend_and_one_outbox(self):
        ready = Barrier(2)
        errors, results = [], []
        def admission(*args, **kwargs):
            self.assertFalse(transaction.get_connection().in_atomic_block)
            ready.wait(timeout=10)
        def start():
            close_old_connections()
            try:
                results.append(views._charge_roo_points_for_article(self.request,
                    context=self.context, payload=self.payload()))
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()
        with patch.object(views, '_validate_article_start_admission', side_effect=admission):
            workers = [Thread(target=start), Thread(target=start)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(15)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result[3] is None for result in results))
        self.assertEqual(results[0][1].pk, results[1][1].pk)
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertEqual(ContentFactoryDispatchOutbox.objects.count(), 1)
        self.assertEqual(self.balance(self.payer), 8_000_000)

    def test_two_outbox_sweeps_claim_only_one_remote_delivery(self):
        self.charge(self.payload())
        entered, release = Event(), Event()
        errors, results = [], []
        now = timezone.now() + timedelta(minutes=1)
        def deliver(row):
            self.assertFalse(transaction.get_connection().in_atomic_block)
            entered.set()
            self.assertTrue(release.wait(10))
            return 'delivered', '', 'only-child'
        def first_sweep():
            close_old_connections()
            try:
                results.append(dispatch_outbox.process_dispatch_outbox(now=now))
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()
        with patch.object(dispatch_outbox, '_deliver', side_effect=deliver) as delivery:
            worker = Thread(target=first_sweep)
            worker.start()
            try:
                self.assertTrue(entered.wait(10))
                self.assertEqual(dispatch_outbox.process_dispatch_outbox(now=now)['processed'], 0)
            finally:
                release.set()
                worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors)
        delivery.assert_called_once()
        self.assertEqual(results[0]['delivered'], 1)
        row = ContentFactoryDispatchOutbox.objects.get()
        self.assertEqual((row.state, row.run_id, row.attempts), ('delivered', 'only-child', 1))
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
