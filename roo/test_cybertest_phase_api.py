"""The delivery manifest is accepted only from the authenticated scan service."""
from unittest.mock import MagicMock, patch
from uuid import UUID
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from roo import cybertest_checkout as checkout, cybertest_phase_checkout
from roo.cybertest_models import CybertestCheckout
from roo.cybertest_policy import CheckoutError, binding, binding_digest, token_digest
from roo.test_cybertest_delivery import AUDIT, basic, evidence, upgrade, usage

CHECKOUT = '00000000-0000-4000-8000-000000000009'


@override_settings(CYBERTEST_BILLING_API_KEY='synthetic-phase-service-key-not-secret')
class PhaseApiTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.receipt = UUID('00000000-0000-4000-8000-000000000001')
        self.audit = '00000000-0000-4000-8000-000000000002'
        self.url = f'/api/v1/points/cybertest/quotes/{self.receipt}/settle-delivery/'
        self.body = {'audit_id': self.audit, 'evidence': {'report': {'persisted': False}}, 'costs': None}

    def test_browser_cannot_assert_delivery_or_trigger_refund(self):
        with patch('roo.cybertest_checkout.settle_delivery') as settle:
            response = self.client.post(self.url, self.body, format='json')
        self.assertEqual(response.status_code, 403)
        settle.assert_not_called()

    def test_recovery_is_service_only_and_returns_no_plan_to_unauthenticated_browser(self):
        url = '/api/v1/points/cybertest/quotes/recover/'
        with patch('roo.cybertest_checkout.recover_quote', create=True, return_value=None) as recover:
            self.assertEqual(self.client.post(url, {'binding': {}, 'token': 't'*43}, format='json').status_code, 403)
            recover.assert_not_called()
            response = self.client.post(url, {'binding': {}, 'token': 't'*43}, format='json', HTTP_X_CYBERTEST_KEY='synthetic-phase-service-key-not-secret')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'receipt': None})
        recover.assert_called_once_with({}, 't'*43)

    def test_service_passes_manifest_to_transaction_and_disables_caching(self):
        with patch('roo.cybertest_checkout.settle_delivery', return_value={'status': 'refunded'}) as settle:
            response = self.client.post(self.url, self.body, format='json', HTTP_X_CYBERTEST_KEY='synthetic-phase-service-key-not-secret')
        self.assertEqual(response.status_code, 200)
        settle.assert_called_once_with(self.receipt, self.audit, self.body['evidence'], None)
        self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_recovery_accepts_only_a_bounded_architecture_answer(self):
        url = '/api/v1/points/cybertest/quotes/recover/'
        key = {'HTTP_X_CYBERTEST_KEY': 'synthetic-phase-service-key-not-secret'}
        with patch('roo.cybertest_checkout.recover_quote', return_value=None) as recover:
            for value in (None, True, {}, 'anything'):
                response = self.client.post(url, {'backend_answer': value}, format='json', **key)
                self.assertEqual(response.status_code, 400)
            recover.assert_not_called()
            response = self.client.post(url, {'binding': {}, 'token': 't'*43, 'backend_answer': 'yes'}, format='json', **key)
            self.assertEqual(response.status_code, 200)
            recover.assert_called_once_with({}, 't'*43, backend_answer='yes')

    def test_service_can_recover_an_upgrade_for_one_specific_parent(self):
        with patch('roo.cybertest_checkout.recover_quote', return_value=None) as recover:
            response = self.client.post('/api/v1/points/cybertest/quotes/recover/',
                {'binding': {}, 'token': 't'*43, 'parent_checkout_id': str(self.receipt)},
                format='json', HTTP_X_CYBERTEST_KEY='synthetic-phase-service-key-not-secret')
        self.assertEqual(response.status_code, 200)
        recover.assert_called_once_with({}, 't'*43, parent_checkout_id=str(self.receipt))

    def test_extra_fields_and_invalid_contract_produce_specific_errors(self):
        with patch('roo.cybertest_checkout.settle_delivery') as settle:
            response = self.client.post(self.url, {**self.body, 'points': 0}, format='json', HTTP_X_CYBERTEST_KEY='synthetic-phase-service-key-not-secret')
        self.assertEqual(response.status_code, 400)
        settle.assert_not_called()
        with patch('roo.cybertest_checkout.settle_delivery', side_effect=CheckoutError('INVALID_DELIVERY', 'Wrong audit.')):
            response = self.client.post(self.url, self.body, format='json', HTTP_X_CYBERTEST_KEY='synthetic-phase-service-key-not-secret')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'INVALID_DELIVERY')


@override_settings(CYBERTEST_BILLING_MODE='test', CYBERTEST_PHASED_SCANS_ENABLED=True,
                   CYBERTEST_FREE_REPOSITORY_IDS=['456'])
class PhaseQuotePricingTests(SimpleTestCase):
    def setUp(self):
        self.checkout_id = UUID('00000000-0000-4000-8000-000000000001')
        self.token = 't' * 43
        self.payer = get_user_model()(pk=123)
        self.intent = {
            'github_actor_id': '123', 'repository_id': '789', 'repository': 'fixture/shop',
            'workspace_id': '00000000-0000-4000-8000-000000000002',
            'mlai_company_id': '00000000-0000-4000-8000-000000000003',
            'mlai_user_id': str(self.payer.pk), 'scope': 'all',
            'purchase': {**basic(), 'commitSha': 'c' * 40, 'sourceManifestSha256': 'd' * 64},
        }
        self.receipts = self.enterContext(patch.object(CybertestCheckout, 'objects'))
        self.receipts.filter.return_value.first.return_value = None
        self.receipts.get_or_create.side_effect = lambda pk, defaults: (CybertestCheckout(id=pk, **defaults), True)
        self.users = self.enterContext(patch.object(checkout, 'get_user_model')).return_value.objects
        self.users.filter.return_value.first.return_value = self.payer
        self.discount = self.enterContext(patch.object(checkout, 'has_monthly_update_discount'))

    def quote(self):
        # Exercise quote creation with models mocked, without opening a database.
        return checkout.create_quote.__wrapped__(self.checkout_id, self.token, self.intent)

    def test_paid_basic_snapshots_the_eligible_payers_discount(self):
        self.discount.return_value = True
        quote = self.quote()
        self.users.filter.assert_called_once_with(pk='123', is_active=True)
        self.discount.assert_called_once_with(self.payer)
        self.assertEqual(quote['pricing_snapshot']['standard_points'], 20)
        self.assertTrue(quote['pricing_snapshot']['monthly_update_discount_applied'])
        self.assertEqual(quote['points'], 10)
        self.assertEqual(quote['purchase_scope']['due_points'], 10)

    def test_paid_basic_uses_started_blocks_and_the_canonical_binding(self):
        self.discount.return_value = False
        checks = self.intent['purchase']['checks']
        checks.extend({'id': f'basic:more-{index}', 'kind': 'source_batch', 'required': True}
                      for index in range(64))
        quote = self.quote()
        self.assertEqual(quote['points'], 40)
        self.assertEqual(quote['due_points'], 40)
        self.assertEqual(quote['pricing_snapshot']['standard_points'], 40)
        self.assertFalse(quote['pricing_snapshot']['monthly_update_discount_applied'])
        self.assertEqual(quote['binding_sha256'], binding_digest(self.intent))
        self.assertEqual(quote['phase_contract']['duePoints'], 20)

    def test_upgrade_halves_only_the_new_charge(self):
        self.discount.return_value = True
        self.intent['purchase'].update(upgrade('large'))
        parent = CybertestCheckout(points=20)
        with patch('roo.cybertest_phase_checkout.lock_upgrade_parent', return_value=parent):
            quote = self.quote()
        self.assertEqual(quote['points'], 100)
        self.assertEqual(quote['total_points'], 120)
        self.assertEqual(quote['pricing_snapshot']['standard_points'], 200)

    def test_sponsored_basic_stays_free_without_discount_lookup(self):
        self.intent['repository_id'] = '456'
        quote = self.quote()
        self.assertTrue(quote['sponsored'])
        self.assertEqual(quote['points'], 20)
        self.assertEqual(quote['due_points'], 0)
        self.discount.assert_not_called()

    def test_quote_replay_preserves_price_before_this_change(self):
        from datetime import datetime, timezone

        intent = binding(self.intent)
        self.receipts.filter.return_value.first.return_value = CybertestCheckout(
            id=self.checkout_id, binding=intent, binding_sha256=binding_digest(intent),
            handoff_hash=token_digest(self.token), points=10, phase_contract=intent['purchase'],
            expires_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
        )
        quote = self.quote()
        self.assertEqual(quote['points'], 10)
        self.assertEqual(quote['pricing_snapshot'], {})
        self.discount.assert_not_called()
        self.receipts.get_or_create.assert_not_called()

    def test_test_mode_never_offers_or_uses_real_prizes(self):
        self.discount.return_value = False
        with patch('community_chat.arcade_passes.available') as available:
            self.assertFalse(self.quote()['sponsored'])
            available.assert_not_called()

    @override_settings(CYBERTEST_BILLING_MODE='live', CYBERTEST_LIVE_BILLING_ENABLED=True)
    def test_live_basic_without_a_pass_still_requires_payment(self):
        self.discount.return_value = False
        with patch('community_chat.arcade_passes.available', return_value=False):
            quote = self.quote()
        self.assertFalse(quote['sponsored'])
        self.assertEqual(quote['due_points'], 20)
        self.assertNotIn('arcade_prize', quote['pricing_snapshot'])

    @override_settings(CYBERTEST_BILLING_MODE='live', CYBERTEST_LIVE_BILLING_ENABLED=True)
    def test_repository_sponsorship_and_upgrade_preserve_prize(self):
        self.discount.return_value = False
        with patch('community_chat.arcade_passes.available') as available:
            self.intent['repository_id'] = '456'
            quote = self.quote()
            self.assertEqual(quote['due_points'], 0)
            self.assertNotIn('arcade_prize', quote['pricing_snapshot'])
            self.intent['repository_id'] = '789'
            self.intent['purchase'].update(upgrade('large'))
            with patch.object(cybertest_phase_checkout, 'lock_upgrade_parent', return_value=CybertestCheckout(points=20)):
                self.assertEqual(self.quote()['due_points'], 200)
            available.assert_not_called()

    @override_settings(CYBERTEST_BILLING_MODE='live', CYBERTEST_LIVE_BILLING_ENABLED=True)
    def test_prize_uses_discounted_amount_and_leaves_expensive_quotes_paid(self):
        self.intent['purchase']['checks'].extend(
            {'id': f'basic:more-{index}', 'kind': 'source_batch', 'required': True}
            for index in range(19 * 64)
        )
        self.discount.return_value = True
        with patch('community_chat.arcade_passes.available', return_value=True) as available:
            quote = self.quote()
            available.assert_called_once_with(self.payer, 'security_scan', 200)
            self.assertEqual((quote['points'], quote['due_points']), (200, 0))
            self.assertEqual(quote['pricing_snapshot']['arcade_prize'], 'security_scan')
        # Over-limit prices are rejected before any pass lookup.
        self.intent['purchase']['checks'].extend(
            {'id': f'basic:extra-{index}', 'kind': 'source_batch', 'required': True}
            for index in range(64)
        )
        self.assertEqual(self.quote()['due_points'], 210)

    def _arcade_checkout(self):
        self.enterContext(override_settings(CYBERTEST_BILLING_MODE='live', CYBERTEST_LIVE_BILLING_ENABLED=True))
        self.discount.return_value = False
        self.available = self.enterContext(patch('community_chat.arcade_passes.available', return_value=True))
        self.redeem = self.enterContext(patch('community_chat.arcade_passes.redeem', return_value=True))
        self.restore = self.enterContext(patch('community_chat.arcade_passes.restore', return_value=True))
        self.wallet = self.enterContext(patch.object(checkout, 'PointsService'))
        self.users.select_for_update.return_value.get.return_value = self.payer
        quote = self.quote()
        self.assertTrue(quote['sponsored'])
        self.assertEqual(quote['due_points'], 0)
        row = CybertestCheckout(id=self.checkout_id, **self.receipts.get_or_create.call_args.kwargs['defaults'])
        self.enterContext(patch.object(row, 'save'))
        self.enterContext(patch.object(checkout, '_get', return_value=row))
        self.audit = UUID('00000000-0000-4000-8000-000000000003')
        checkout.confirm.__wrapped__(self.checkout_id, self.token, self.payer, expected_points=20)
        self.redeem.assert_not_called()
        return row

    def test_charge_and_refund_replays_use_one_prize_and_no_wallet(self):
        self._arcade_checkout()
        for _ in range(2):
            checkout.charge.__wrapped__(self.checkout_id, self.audit, self.intent)
        self.redeem.assert_called_once_with(self.payer, 'security_scan', 20, str(self.checkout_id))
        for _ in range(2):
            checkout.refund_start_failure.__wrapped__(self.checkout_id, self.audit, 'PREPARATION_FAILED')
        self.restore.assert_called_once_with(self.payer, 'security_scan', str(self.checkout_id))
        self.assertFalse(self.wallet.mock_calls)

    def test_lost_prize_race_requires_a_new_quote_without_debit(self):
        row = self._arcade_checkout()
        self.redeem.return_value = False
        with self.assertRaises(CheckoutError) as error:
            checkout.charge.__wrapped__(self.checkout_id, self.audit, self.intent)
        self.assertEqual(error.exception.code, 'ARCADE_PRIZE_UNAVAILABLE')
        self.assertEqual(row.status, 'authorized')
        self.available.return_value = False
        with self.assertRaises(CheckoutError) as error:
            checkout.confirm.__wrapped__(self.checkout_id, self.token, self.payer, expected_points=20)
        self.assertEqual(error.exception.code, 'ARCADE_PRIZE_UNAVAILABLE')
        with patch.object(checkout, '_pending_basic') as pending:
            pending.return_value.select_for_update.return_value.order_by.return_value.first.return_value = row
            selection = {key: value for key, value in self.intent.items() if key != 'purchase'}
            self.assertIsNone(checkout.recover_quote.__wrapped__(selection, self.token))
        self.assertEqual(row.status, 'cancelled')
        self.assertFalse(self.wallet.mock_calls)

    def test_a_started_check_is_found_again_whatever_is_answered_this_time(self):
        """A paused check stays open for days. Its founder has to reach it, not an error."""
        row = CybertestCheckout(id=self.checkout_id, phase_contract={'executionPlan': {'backendAnswer': 'no'}})
        selection = {key: value for key, value in self.intent.items() if key != 'purchase'}

        def recover(answer):
            return checkout.recover_quote.__wrapped__(selection, self.token, backend_answer=answer)

        with patch.object(checkout, '_pending_basic') as pending, patch.object(row, 'save') as save, \
                patch.object(checkout, 'receipt_status', return_value={'status': 'started'}) as found:
            pending.return_value.select_for_update.return_value.order_by.return_value.first.return_value = row
            # Agreed to, but not running yet: the plan and the price stay the ones agreed to.
            for row.status in ('authorized', 'charged'):
                with self.assertRaises(CheckoutError) as error:
                    recover('yes')
                self.assertEqual(error.exception.code, 'BACKEND_ANSWER_LOCKED')
            found.assert_not_called()
            row.status = 'started'
            for answer in ('yes', 'no', 'unsure'):
                self.assertEqual(recover(answer), {'status': 'started'})
                found.assert_called_with(row, include_plan=True)
            save.assert_not_called()

    def test_failed_delivery_without_report_restores_prize_once(self):
        row = self._arcade_checkout()
        checkout.charge.__wrapped__(self.checkout_id, self.audit, self.intent)
        row.dispatched_at = timezone.now()
        row.status = 'started'
        result = {**evidence(), 'auditId': str(self.audit), 'report': {'persisted': False}}
        for _ in range(2):
            cybertest_phase_checkout.settle_delivery.__wrapped__(self.checkout_id, self.audit, result, None)
        self.restore.assert_called_once_with(self.payer, 'security_scan', str(self.checkout_id))
        self.assertFalse(self.wallet.mock_calls)

    def _settle_saved_report(self, result):
        row = self._arcade_checkout()
        checkout.charge.__wrapped__(self.checkout_id, self.audit, self.intent)
        row.dispatched_at = timezone.now()
        row.status = 'started'
        result['auditId'] = str(self.audit)
        with patch('roo.cybertest_notifications.enqueue'):
            cybertest_phase_checkout.settle_delivery.__wrapped__(self.checkout_id, self.audit, result, None)
        self.restore.assert_not_called()
        self.assertFalse(self.wallet.mock_calls)
        return row.settlement

    def test_successful_report_keeps_prize_on_the_original_check(self):
        result = self._settle_saved_report(evidence())
        self.assertTrue(result['delivery']['minimumMet'])

    def test_partial_report_can_continue_under_original_prize(self):
        result = evidence()
        result['checks'][0]['status'] = 'incomplete'
        settlement = self._settle_saved_report(result)
        self.assertEqual(settlement['delivery']['status'], 'partial')
        self.assertEqual(settlement['basis'], 'sponsored_not_delivered')
        self.assertEqual((settlement['charge_microroo'], settlement['refund_microroo']), (0, 0))


@override_settings(CYBERTEST_CHARGE_NEEDS_DOUBLE_CHECK_ENABLED=True, CYBERTEST_COMPLETION_NOTICES_ENABLED=False)
class DoubleCheckSettlementTests(SimpleTestCase):
    """The stored receipt and ledger calls of a check whose double-check never finished; no database."""
    def setUp(self):
        self.payer = get_user_model()(pk=123)
        self.row = CybertestCheckout(
            points=20, test_mode=False, status='started', dispatched_at=timezone.now(), audit_id=UUID(AUDIT),
            user=self.payer, pricing_snapshot={'usd_per_aud': '0.5', 'aud_per_point': '2'},
            phase_contract={**basic(), 'commitSha': 'c' * 40, 'sourceManifestSha256': 'd' * 64},
            expires_at=timezone.now(), binding={'mlai_user_id': '123'})
        self.enterContext(patch.object(checkout, '_get', return_value=self.row))
        self.saved = self.enterContext(patch.object(CybertestCheckout, 'save'))
        self.points = self.enterContext(patch.object(checkout, 'PointsService'))
        self.points.refund.return_value = (None, True)
        self.points.spend_microroo.return_value = (MagicMock(pk='ledger-row'), True)
        self.evidence = evidence()
        self.evidence['checks'][2]['status'] = 'error'
        self.costs = {**usage(2.5)}

    def settle(self):
        return cybertest_phase_checkout.settle_delivery.__wrapped__(self.row.pk, AUDIT, self.evidence, self.costs)

    def test_only_the_ai_cost_is_kept_and_the_receipt_says_why(self):
        settled = self.settle()['settlement']
        self.assertEqual((settled['basis'], settled['charge_microroo'], settled['refund_microroo']),
                         ('double_check_not_delivered', 2_500_000, 17_500_000))
        self.assertEqual((self.row.status, self.row.failure_code), ('started', 'DOUBLE_CHECK_NOT_DELIVERED'))
        self.assertEqual(self.points.refund.call_args.kwargs['delta'], 20)
        self.assertEqual(self.points.spend_microroo.call_args.kwargs['delta_microroo'], 2_500_000)
        for call in (self.points.refund.call_args, self.points.spend_microroo.call_args):
            self.assertIn('double-check', call.kwargs['description'])

    def test_repeating_the_call_moves_points_once_even_after_the_rule_is_switched_off(self):
        first = self.settle()
        with override_settings(CYBERTEST_CHARGE_NEEDS_DOUBLE_CHECK_ENABLED=False):
            self.assertEqual(self.settle(), first)
        self.assertEqual(self.points.refund.call_count, 1)
        self.assertEqual(self.points.spend_microroo.call_count, 1)
        self.assertEqual(self.saved.call_count, 1)

    def test_a_full_charge_made_before_the_rule_stays_as_it_is(self):
        with override_settings(CYBERTEST_CHARGE_NEEDS_DOUBLE_CHECK_ENABLED=False):
            first = self.settle()
        self.assertEqual((first['settlement']['basis'], self.row.failure_code), ('phase_delivered', ''))
        self.assertEqual(self.settle(), first)
        self.points.refund.assert_not_called()

    def test_required_work_that_is_missing_keeps_its_own_reason(self):
        self.evidence['checks'][0]['status'] = 'incomplete'
        self.assertEqual(self.settle()['settlement']['basis'], 'model_usage_only')
        self.assertEqual(self.row.failure_code, 'DELIVERY_MINIMUM_NOT_MET')

    def test_no_deeper_check_builds_on_it_even_when_the_ai_cost_reached_the_price(self):
        self.costs = usage(99)
        self.assertEqual(self.settle()['settlement']['charge_microroo'], 20_000_000)
        intent = {'mlai_user_id': '123', 'purchase': {**upgrade(), 'commitSha': 'c' * 40, 'sourceManifestSha256': 'd' * 64}}
        with self.assertRaises(CheckoutError) as raised:
            cybertest_phase_checkout.lock_upgrade_parent(intent, test_mode=False, checkout_id=CHECKOUT)
        self.assertEqual(raised.exception.code, 'UPGRADE_UNAVAILABLE')
