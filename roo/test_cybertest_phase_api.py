"""The delivery manifest is accepted only from the authenticated scan service."""
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient
from roo import cybertest_checkout as checkout
from roo.cybertest_models import CybertestCheckout
from roo.cybertest_policy import CheckoutError, binding, binding_digest, token_digest
from roo.test_cybertest_delivery import basic, upgrade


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
        self.payer = SimpleNamespace(pk=123)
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
