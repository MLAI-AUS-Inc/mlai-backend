"""Synthetic Play purchases only. No Google credentials or outbound network."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.tests.test_account_profiles import credentials_for
from roo.models import GooglePlayPurchase, Ledger, PointsAccount
from roo.play_purchases import catalogue, grant, reverse
from roo.services import PointsService
from roo.play_verification import (
    InvalidPurchase, Receipt, Unavailable, binding, configured, consume, digest, verify, voided_tokens,
)

PRODUCT = "au.mlai.chat.roo.digital.10"
TOKEN = "synthetic-token"
OWNER = "a" * 64
RECEIPT = Receipt(digest(TOKEN), PRODUCT, OWNER, False, False)


class VerificationTests(SimpleTestCase):
    @patch("roo.play_verification._call")
    def test_purchase_validation(self, call):
        data = dict(productId=PRODUCT, purchaseState=0, consumptionState=0,
                    obfuscatedExternalAccountId=OWNER)
        call.return_value = data
        self.assertEqual(verify(PRODUCT, TOKEN), RECEIPT)
        call.assert_called_once_with(f"/products/{PRODUCT}/tokens/{TOKEN}")
        for change in (
            dict(productId="other"), dict(purchaseToken="other"),
            dict(purchaseState=2), dict(purchaseState=1), dict(purchaseState=False),
            dict(purchaseType=2), dict(quantity=2), dict(refundableQuantity=0),
            dict(obfuscatedExternalAccountId=None), dict(consumptionState=4),
        ):
            call.return_value = {**data, **change}
            with self.assertRaises(InvalidPurchase):
                verify(PRODUCT, TOKEN)
        call.return_value = {**data, "purchaseType": 0}
        self.assertTrue(verify(PRODUCT, TOKEN).test)
        consume(PRODUCT, TOKEN)
        call.assert_called_with(f"/products/{PRODUCT}/tokens/{TOKEN}:consume", post=True)

    @patch("roo.play_verification._call")
    def test_reject_invalid_sku_before_lookup(self, call):
        for product, token in (("unexpected", TOKEN), (PRODUCT, "../?secret=true")):
            with self.assertRaises(InvalidPurchase):
                verify(product, token)
        call.assert_not_called()

    @patch("roo.play_verification.is_isolated_staging", return_value=False)
    def test_keyless_mount_and_trusted_token_destinations(self, staging):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "identity.json"
            cert = path.with_name("certificate.json")
            key = path.with_name("host.key")
            pem = path.with_name("host.pem")
            cert.write_text(json.dumps({"cert_configs": {"workload": {
                "key_path": str(key), "cert_path": str(pem),
            }}}))
            source = {
                "type": "external_account",
                "audience": "//iam.googleapis.com/projects/123456/locations/global/"
                            "workloadIdentityPools/play-test/providers/x509",
                "subject_token_type": "urn:ietf:params:oauth:token-type:mtls",
                "token_url": "https://sts.mtls.googleapis.com/v1/token",
                "credential_source": {"certificate": {"certificate_config_location": str(cert)}},
                "service_account_impersonation_url":
                    "https://iamcredentials.mtls.googleapis.com/v1/projects/-/serviceAccounts/"
                    "example@example-project.iam.gserviceaccount.com:generateAccessToken",
            }
            with override_settings(MLAI_PLAY_CREDENTIALS_FILE=str(path)):
                self.assertFalse(configured())
                path.write_text(json.dumps(source))
                self.assertFalse(configured())
                key.touch()
                pem.touch()
                self.assertTrue(configured())
                staging.return_value = True
                self.assertFalse(configured())
                staging.return_value = False
                for field in ("audience", "token_url", "service_account_impersonation_url",
                              "credential_source", "subject_token_type", "type"):
                    path.write_text(json.dumps({**source, field: "https://example.invalid"}))
                    self.assertFalse(configured(), field)

    @override_settings(MLAI_PLAY_CREDENTIALS_FILE="")
    def test_disabled_verification_fails_closed(self):
        with self.assertRaises(Unavailable):
            verify(PRODUCT, TOKEN)

    @override_settings(MLAI_PLAY_TEST_ACCOUNT_TOKENS=("tester",),
                       MLAI_PLAY_TEST_SALES_ENABLED=True, MLAI_PLAY_SALES_ENABLED=False)
    @patch("roo.play_purchases.configured", return_value=True)
    @patch("roo.play_purchases.remaining_test_credit", return_value=20_000_000)
    def test_licence_testing_does_not_enable_commercial_offers(self, remaining, configured):
        from community_chat.volunteer.badges.eligibility import synthetic_ids

        tester = SimpleNamespace(community_chat_profile_id="tester")
        member = SimpleNamespace(community_chat_profile_id="member")
        self.assertIn("tester", synthetic_ids())
        self.assertNotEqual(binding(tester), binding(member))
        self.assertEqual(catalogue(member), [])
        self.assertEqual([item["microroo"] for item in catalogue(tester)], [10_000_000, 20_000_000])
        with override_settings(MLAI_PLAY_TEST_SALES_ENABLED=False, MLAI_PLAY_SALES_ENABLED=True):
            self.assertEqual(catalogue(tester), [])
            self.assertEqual(len(catalogue(member)), 3)
        remaining.assert_called_once_with(tester)

    def test_request_rejects_untrusted_account_or_amount(self):
        from community_chat.play_iap_views import PlayRequest

        data = {"product_id": PRODUCT, "purchase_token": TOKEN}
        self.assertTrue(PlayRequest(data=data).is_valid())
        for change in ({"amount": 1}, {"user_id": 1}, {"product_id": "unknown"}, {"purchase_token": ""}):
            self.assertFalse(PlayRequest(data={**data, **change}).is_valid())

    @patch("roo.play_verification._call")
    def test_voided_pagination(self, call):
        call.side_effect = [
            {"voidedPurchases": [{"purchaseToken": TOKEN}], "tokenPagination": {"nextPageToken": "2"}},
            {"voidedPurchases": [{"purchaseToken": "other"}]},
        ]
        self.assertEqual(list(voided_tokens()), [digest(TOKEN), digest("other")])
        call.assert_called_with("/voidedpurchases", params={"token": "2"})


@override_settings(MLAI_PLAY_TEST_ACCOUNT_TOKENS=(), MLAI_PLAY_SALES_ENABLED=False,
                   COMMUNITY_CHAT_SIGNUP_ENABLED=False)
class PlayTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="play@example.com")
        self.receipt = replace(RECEIPT, owner=binding(self.user))
        self.credentials = credentials_for(self.user)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.credentials.access_token}")
        self.path = "/api/v1/community-chat/play-iap/"

    def post(self, **extra):
        return self.client.post(self.path + "transactions/",
                                dict(product_id=PRODUCT, purchase_token=TOKEN, **extra), format="json")

    def test_closed_catalogue_no_wallet_and_no_client_amount(self):
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["available"])
        self.assertFalse(PointsAccount.objects.filter(user=self.user).exists())
        self.assertEqual(self.post(amount=99).status_code, 400)

    def test_delivery_and_refund_idempotent_after_partial_use(self):
        grant(self.user, self.receipt)
        grant(self.user, self.receipt)
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual((account.digital_balance_microroo, account.balance_microroo), (10_000_000, 0))
        charge, _ = PointsService.spend(
            user=self.user, delta=7, source="MERCH", description="T-shirt",
            created_by_slack_id="", idempotency_key="shirt",
        )
        self.assertEqual(PointsService.get_available_microroo(self.user), 3_000_000)
        self.assertEqual(PointsService.wallet_summary(self.user)["lifetime_earned"], 0)
        self.assertTrue(reverse(self.receipt.fingerprint))
        self.assertFalse(reverse(self.receipt.fingerprint))
        self.assertTrue(grant(self.user, self.receipt).refunded_at)
        account.refresh_from_db()
        self.assertEqual(account.digital_balance_microroo, 0)
        self.assertEqual(account.digital_refund_debt_microroo, 7_000_000)
        PointsService.refund(
            user=self.user, delta=7, source="MERCH", description="Return",
            created_by_slack_id="", idempotency_key="return", original_spend_id=charge.pk,
            reverse_lifetime_spent=True,
        )
        self.assertEqual(PointsService.get_available_microroo(self.user), 0)
        account.refresh_from_db()
        self.assertEqual(account.digital_refund_debt_microroo, 0)
        self.assertEqual(account.lifetime_earned_microroo, 0)
        self.assertEqual(Ledger.objects.filter(reference_type="PLAY_IAP").count(), 2)

    def test_reject_wrong_account_environment_or_preconsumed(self):
        for fields in (dict(owner=OWNER), dict(test=True), dict(consumed=True)):
            with self.assertRaises(InvalidPurchase):
                grant(self.user, replace(self.receipt, **fields))
        self.assertFalse(GooglePlayPurchase.objects.exists())

    @patch("roo.play_purchases.configured", return_value=True)
    def test_test_limit_does_not_reset_after_refund(self, _configured):
        with override_settings(MLAI_PLAY_TEST_ACCOUNT_TOKENS=(str(self.user.community_chat_profile_id),),
                               MLAI_PLAY_TEST_SALES_ENABLED=True, MLAI_PLAY_CREDENTIALS_FILE="synthetic"):
            for i in range(2):
                row = grant(self.user, replace(self.receipt, product="au.mlai.chat.roo.digital.50",
                                                fingerprint=digest(str(i)), test=True))
                reverse(row.pk)
            self.assertEqual(catalogue(self.user), [])
            with self.assertRaises(InvalidPurchase):
                grant(self.user, replace(self.receipt, test=True))

    @patch("community_chat.play_iap_views.consume")
    @patch("community_chat.play_iap_views.verify")
    def test_consumption_timeout_recovered_without_regrant(self, verify_mock, consume_mock):
        verify_mock.side_effect = [self.receipt, replace(self.receipt, consumed=True)]
        consume_mock.side_effect = Unavailable()
        self.assertEqual(self.post().status_code, 503)
        result = self.post()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data["digital_balance_microroo"], 10_000_000)
        self.assertEqual(result.data["transaction_id"], digest(TOKEN))
        self.assertTrue(GooglePlayPurchase.objects.get().consumed_at)
        consume_mock.assert_called_once()

    @patch("community_chat.play_iap_views.consume")
    def test_revocation_before_grant(self, consume_mock):
        def revoke(*args):
            session = self.credentials.session
            session.revoked_at = timezone.now()
            session.save(update_fields=["revoked_at"])
            return self.receipt
        with patch("community_chat.play_iap_views.verify", side_effect=revoke):
            self.assertEqual(self.post().status_code, 401)
        self.assertFalse(GooglePlayPurchase.objects.exists())
        consume_mock.assert_not_called()

    @patch("community_chat.play_iap_views.consume")
    @patch("community_chat.play_iap_views.verify")
    def test_all_three_packs_deliver_once_and_are_repeatable(self, verify_mock, consume_mock):
        for size in (10, 20, 50):
            sku = f"au.mlai.chat.roo.digital.{size}"
            token = f"synthetic-purchase-{size}"
            receipt = replace(self.receipt, product=sku, fingerprint=digest(token))
            verify_mock.return_value = receipt
            payload = {"product_id": sku, "purchase_token": token}
            response = self.client.post(self.path + "transactions/", payload, format="json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["transaction_id"], digest(token))
            self.assertNotIn(token, str(response.data))
            verify_mock.return_value = replace(receipt, consumed=True)
            self.assertEqual(self.client.post(self.path + "transactions/", payload, format="json").status_code, 200)
        self.assertEqual(consume_mock.call_count, 3)
        self.assertEqual(PointsAccount.objects.get(user=self.user).digital_balance_microroo, 80_000_000)
        self.assertEqual(GooglePlayPurchase.objects.filter(consumed_at__isnull=False).count(), 3)
        self.assertEqual(Ledger.objects.filter(reference_type="PLAY_IAP").count(), 3)
        grant(self.user, replace(self.receipt, fingerprint=digest("a-new-order")))
        self.assertEqual(PointsAccount.objects.get(user=self.user).digital_balance_microroo, 90_000_000)

    def test_purchase_cannot_be_rebound_to_another_member(self):
        grant(self.user, self.receipt)
        second = get_user_model().objects.create_user(email="second@example.invalid")
        with self.assertRaises(InvalidPurchase):
            grant(second, replace(self.receipt, owner=binding(second)))
        self.assertFalse(PointsAccount.objects.filter(user=second).exists())


@skipUnless(connection.vendor == "postgresql", "Requires row locks")
@override_settings(MLAI_PLAY_TEST_ACCOUNT_TOKENS=())
class PlayConcurrencyTests(TransactionTestCase):
    def test_concurrent_redeliveries_then_parallel_reversals(self):
        user = get_user_model().objects.create_user(email="play-retries@example.invalid")
        receipt = replace(RECEIPT, owner=binding(user))
        barrier = Barrier(4)

        def deliver(refund):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                if refund:
                    return reverse(receipt.fingerprint)
                return grant(user, receipt).pk
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(deliver, [False] * 4)), [receipt.fingerprint] * 4)
            account = PointsAccount.objects.get(user=user)
            self.assertEqual(account.digital_balance_microroo, 10_000_000)
            self.assertEqual(sum(pool.map(deliver, [True] * 4)), 1)
        account.refresh_from_db()
        self.assertEqual((account.digital_balance_microroo, account.digital_refund_debt_microroo), (0, 0))
        self.assertEqual(GooglePlayPurchase.objects.count(), 1)
        self.assertEqual(Ledger.objects.filter(reference_type="PLAY_IAP").count(), 2)
