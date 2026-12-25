"""An article is paid for once, by the startup it is written for: the real ledger behind the charge."""
from unittest.mock import patch

from django.test import TestCase

from content_factory.dispatch_models import ContentFactoryDispatchOutbox
from content_factory.models import ContentFactoryJob
from core.models import User
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from integrations.services.article_generation import (
    ArticleGenerationError,
    _charge_content_factory_user,
    _refund_content_factory_request,
)
from organizations.models import Organization
from roo.models import Ledger, PointsAccount
from roo.services import PointsService


class ArticleChargeTests(TestCase):
    def setUp(self):
        self.slack_user_id = "U_TEST_123"
        self.user = User.objects.create_user(email="writer@example.com", password="password", slack_id=self.slack_user_id)
        PointsAccount.objects.create(user=self.user, balance=20)
        self.org = Organization.objects.create(domain="mlai.au", name="Test Org")
        self.profile = VibeRaisingProfile.objects.create(user=self.user, role='founder')
        self.profile.active_company = VibeRaisingCompany.objects.create(
            profile=self.profile, organization=self.org, name="Test Org", domain=self.org.domain)
        self.profile.save(update_fields=['active_company'])

    @patch("integrations.services.article_generation.http_requests.post")
    def test_raw_article_debit_needs_same_company_proof_and_cannot_reuse_a_refund(self, post):
        for shape in ('unbound', 'other-company', 'refunded', 'valid-six', 'valid-twelve'):
            with self.subTest(shape=shape):
                amount = 12 if shape == 'valid-twelve' else 6
                PointsService.credit_purchased_topup(user=self.user, delta=amount,
                    description='Replay fixture funding', idempotency_key=f'funding-{shape}')
                key = f'raw-{shape}'
                original, _ = PointsService.spend(user=self.user, delta=amount, source='CONTENT_FACTORY',
                    description='Original article fixture', created_by_slack_id=self.slack_user_id, idempotency_key=f'content_factory:charge:{key}',
                    reference_type='CONTENT_FACTORY', reference_id=key)
                if shape != 'unbound':
                    if shape == 'other-company':
                        other_org = Organization.objects.create(domain='other.test', name='Other startup')
                        VibeRaisingCompany.objects.create(profile=self.profile, organization=other_org,
                            name='Other startup', domain=other_org.domain)
                    ContentFactoryJob.objects.create(job_id=f'proof-{shape}', client_request_id=key,
                        domain='other.test' if shape == 'other-company' else 'mlai.au',
                        billing_ledger=original, billing_amount=amount)
                payload = {'client_request_id': key, 'topic': 'AI Agents'}
                if shape == 'refunded':
                    refund = _refund_content_factory_request(user=self.user, slack_user_id=self.slack_user_id,
                        article_request=payload, resolved_domain='mlai.au', reason='Original failed request')
                    # No refunded job may be required to detect the ledger marker.
                    ContentFactoryJob.objects.filter(client_request_id=key).delete()
                    ContentFactoryDispatchOutbox.objects.create(client_request_id=key, organization=self.org,
                        payload={'billing_user_id': str(self.user.pk), 'request': {
                            'domain': 'mlai.au', 'roo_points_ledger_id': str(original.pk)}})
                    repeated = _refund_content_factory_request(user=self.user, slack_user_id=self.slack_user_id,
                        article_request=payload, resolved_domain='mlai.au', reason='Repeated failed request')
                    self.assertEqual(refund.pk, repeated.pk)
                before = PointsService.get_balance(self.user)['balance']
                spends = Ledger.objects.filter(kind='SPEND').count()
                if shape.startswith('valid-'):
                    _, replay, points = _charge_content_factory_user(user=self.user, created_by_slack_id=self.slack_user_id,
                        article_request=payload, resolved_domain='mlai.au', prevalidated_admission=True)
                    self.assertEqual((replay.pk, points), (original.pk, amount))
                else:
                    with self.assertRaises(ArticleGenerationError) as error:
                        _charge_content_factory_user(user=self.user, created_by_slack_id=self.slack_user_id,
                            article_request=payload, resolved_domain='mlai.au', prevalidated_admission=True)
                    self.assertEqual(error.exception.code, 'content_factory_billing_key_conflict')
                self.assertEqual(PointsService.get_balance(self.user)['balance'], before)
                self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), spends)
        post.assert_not_called()

    def test_shared_charge_revalidates_a_concurrently_inserted_other_company_debit(self):
        spend = PointsService.spend
        key = 'concurrent-other-company'
        other_org = Organization.objects.create(domain='other.test', name='Other startup')
        VibeRaisingCompany.objects.create(profile=self.profile, organization=other_org, name='Other startup', domain=other_org.domain)
        originals = []
        def competing_spend(**kwargs):
            original, _ = spend(**kwargs)
            originals.append(original)
            ContentFactoryJob.objects.create(job_id='other-company-concurrent-proof', domain='other.test',
                client_request_id=key, billing_ledger=original, billing_amount=12)
            return spend(**kwargs)
        with patch.object(PointsService, 'spend', side_effect=competing_spend):
            with self.assertRaises(ArticleGenerationError) as error:
                _charge_content_factory_user(user=self.user, created_by_slack_id=self.slack_user_id,
                    article_request={'client_request_id': key, 'topic': 'AI Agents', 'expected_cost_points': 12},
                    resolved_domain='mlai.au', prevalidated_admission=True)
        self.assertEqual(error.exception.code, 'content_factory_billing_key_conflict')
        self.assertEqual(Ledger.objects.filter(kind='SPEND').count(), 1)
        self.assertEqual(Ledger.objects.get(kind='SPEND').pk, originals[0].pk)
        self.assertEqual(PointsService.get_balance(self.user)['balance'], 8)
        self.assertFalse(Ledger.objects.filter(kind='REFUND').exists())
        self.assertEqual(ContentFactoryJob.objects.get(client_request_id=key).domain, 'other.test')
