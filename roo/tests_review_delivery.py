"""Run the Australian pack scenarios through both endpoints with a fake Apple verifier."""

from unittest.mock import Mock, patch
from uuid import uuid4

from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.models.InAppOwnershipType import InAppOwnershipType
from appstoreserverlibrary.models.JWSTransactionDecodedPayload import JWSTransactionDecodedPayload
from appstoreserverlibrary.models.Type import Type
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.tests.test_account_profiles import credentials_for
from roo.apple_models import AppleIapNotification, AppleIapTransaction
from roo.apple_purchases import remaining_sandbox_allowance
from roo.models import Ledger, PointsAccount


@override_settings(COMMUNITY_CHAT_SIGNUP_ENABLED=False, APPLE_IAP_ENABLED=True)
class AppleReviewDeliveryTests(TestCase):
    root = "/api/v1/community-chat/apple-iap/"

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="sandbox@example.test")
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials_for(self.user).access_token}")
        self.clock = int(timezone.now().timestamp() * 1000)
        self.apple = Mock()

    def notify(self, kind, environment="sandbox", nested=True):
        self.clock += 1
        event = Mock(notificationUUID=str(uuid4()), version="2.0", subtype=None, signedDate=self.clock)
        event.notificationType.value = kind
        event.data.signedTransactionInfo = "test.nested.signature" if nested else None
        self.apple.verify_and_decode_notification.return_value = event
        payload = {"signedPayload": f"test.{self.clock}.signature"}
        for _ in range(2):
            result = APIClient().post(self.root + f"notifications/{environment}/", payload, format="json")
            self.assertEqual(result.status_code, 200)
            self.assertTrue(result.data["received"])

    def check_balance(self, points):
        row = PointsAccount.objects.get(user=self.user)
        self.assertEqual(row.digital_balance_microroo, points * 1_000_000)
        self.assertEqual(row.digital_refund_debt_microroo, 0)
        self.assertEqual((row.earned_balance_microroo, row.balance_microroo, row.lifetime_earned), (0, 0, 0))

    def test_all_au_packs_replay_interruption_refund_and_reversal(self):
        account_id = str(self.user.community_chat_profile_id)
        with self.settings(APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=(account_id,)), patch(
            "roo.apple_verification._verifier", return_value=self.apple,
        ) as factory:
            total = 0
            for points, price in [(10, 19990), (20, 36990), (50, 63990)]:
                key = f"au.mlai.chat.roo.digital.{points}"
                catalogue = self.client.get(self.root)
                self.assertIn({"id": key, "microroo": points * 1_000_000}, catalogue.data["products"])
                self.clock += 1
                decoded = JWSTransactionDecodedPayload(
                    transactionId=str(points), originalTransactionId=str(points),
                    bundleId="au.mlai.chat", environment=Environment.SANDBOX,
                    productId=key, quantity=1, type=Type.CONSUMABLE,
                    inAppOwnershipType=InAppOwnershipType.PURCHASED,
                    appAccountToken=account_id, purchaseDate=self.clock,
                    signedDate=self.clock, currency="AUD", price=price,
                )
                self.apple.verify_and_decode_signed_transaction.return_value = decoded
                if points == 20:
                    self.notify("ONE_TIME_CHARGE")
                for _ in range(2):
                    response = self.client.post(self.root + "transactions/", {
                        "signed_transaction": f"test.{points}.signature",
                    }, format="json")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data["transaction_id"], str(points))
                    self.assertEqual(response.data["product_id"], key)
                    self.assertTrue(response.data["acknowledged"])
                    self.check_balance(total + points)
                if points != 20:
                    self.notify("ONE_TIME_CHARGE")
                self.check_balance(total + points)
                self.notify("REFUND")
                self.check_balance(total)
                self.notify("REFUND_REVERSED")
                total += points
                self.check_balance(total)
                factory.assert_called_with(Environment.SANDBOX)
                row = AppleIapTransaction.objects.get(product_id=key)
                self.assertEqual((row.currency, row.price_milliunits, row.status), ("AUD", price, "credited"))
            self.assertEqual(remaining_sandbox_allowance(self.user), 20_000_000)
            self.assertEqual(AppleIapNotification.objects.filter(status="completed").count(), 9)
            self.assertEqual(AppleIapTransaction.objects.count(), 3)
            self.assertEqual(Ledger.objects.filter(reference_type="APPLE_IAP").count(), 9)
            current = self.client.get(self.root).data
            self.assertEqual(current["digital_balance_microroo"], 80_000_000)
            self.assertEqual(current["digital_refund_debt_microroo"], 0)
            self.assertEqual(len(current["products"]), 2)
            with self.settings(APPLE_IAP_ENABLED=False):
                paused = self.client.get(self.root).data
                self.assertFalse(paused["available"])
                self.assertEqual(paused["digital_balance_microroo"], 80_000_000)

    def test_duplicate_test_notifications_never_create_a_balance(self):
        with patch("roo.apple_verification._verifier", return_value=self.apple) as factory:
            for environment in (Environment.SANDBOX, Environment.PRODUCTION):
                self.notify("TEST", environment=environment.value.lower(), nested=False)
                factory.assert_called_with(environment)
        self.assertEqual(AppleIapNotification.objects.filter(status="completed").count(), 2)
        self.assertFalse(AppleIapTransaction.objects.exists())
        self.assertFalse(Ledger.objects.exists())
