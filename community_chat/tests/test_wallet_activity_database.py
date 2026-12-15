"""Exercise the account-scoped Chat read over real Roo ledger rows."""

from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase

from roo.models import CodingTurn, Ledger
from roo.services import PointsService
from roo.tests_coding import create_account_session, ensure_pricing

PATH = "/api/v1/my-startup/points/me/activity/"


class WalletActivityTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = get_user_model().objects.create_user(email="member@example.invalid")
        self.other = get_user_model().objects.create_user(email="other@example.invalid")
        self.client.force_authenticate(self.member)

    def entry(self, amount, kind, **kwargs):
        return Ledger.objects.create(
            user=self.member, delta_microroo=amount, kind=kind,
            description="private note", created_by_slack_id="private actor",
            reference_id="private reference", **kwargs,
        )

    def page(self, **params):
        response = self.client.get(PATH, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("private", response.content.decode())
        return response.data

    def test_exact_legacy_amounts_and_distinct_refund_and_charge(self):
        Ledger.objects.create(user=self.other, delta=99, kind="EARN")
        old = self.entry(None, None, points_delta=2)
        # Ledger.save fills the modern columns on new rows.
        Ledger.objects.filter(pk=old.pk).update(delta=None, delta_microroo=None, points_delta_microroo=None)
        self.entry(None, None, points_delta_microroo=-1)
        self.entry(-125000, "SPEND", delta=0, digital_delta_microroo=-50000,
                   reference_type="KIMI_MODEL_CALL")
        self.entry(125000, "REFUND", digital_delta_microroo=50000, reference_type="KIMI_MODEL_CALL")
        self.entry(0, "EARN")
        rows = self.page(user_id=self.other.pk)["results"]
        self.assertEqual([(r["category"], r["amount_roo"]) for r in rows], [
            ("refunded", "0.125000"), ("spent", "-0.125000"),
            ("spent", "-0.000001"), ("earned", "2.000000"),
        ])
        self.assertEqual(rows[1]["title"], "Kimi coding")
        self.assertEqual(rows[1]["digital_roo"], "-0.050000")
        self.assertNotIn("digital_roo", rows[2])

    def test_public_titles_do_not_expose_internal_details(self):
        self.entry(-1, "SPEND", reference_type="ROO_WARDROBE", source="TOOLS")
        for kind, operation, amount in (("SPEND", "charge", -2), ("REFUND", "refund", 2)):
            self.entry(amount, kind, reference_type="CONTENT_FACTORY",
                       idempotency_key=f"content_factory:topic_generation:{operation}:private")
        self.assertEqual([row["title"] for row in self.page()["results"]],
                         ["Topic generation", "Topic generation", "Roo wardrobe purchase"])

    def test_unsettled_hold_changes_availability_without_a_spend(self):
        PointsService.award(user=self.member, delta=2, source="TASK", description="Fixture",
                            created_by_slack_id="", idempotency_key="wallet-hold-fixture")
        session, _ = create_account_session(self.member)
        CodingTurn.objects.create(
            user=self.member, account_session=session, device_id=uuid4(), local_session_id=uuid4(),
            idempotency_key=uuid4(), pricing_version=ensure_pricing(), reserved_microroo=125000,
        )
        balance = self.client.get("/api/v1/my-startup/points/me/balance/").data
        self.assertEqual(balance["reserved_roo"], "0.125000")
        self.assertEqual(balance["balance_roo"], "1.875000")
        self.assertEqual([row["category"] for row in self.page()["results"]], ["earned"])

    def test_categories_and_filters_across_all_history(self):
        reward = self.entry(2000000, "EARN", reference_type="VOLUNTEER_LEVEL_BONUS")
        self.entry(-1000000, "SPEND", reference_type="MANUAL_ADJUSTMENT")
        self.entry(3000000, "ADJUST", reference_type="ACCOUNT_MERGE")
        self.entry(5000000, "EARN", source="purchased_topup")
        self.entry(0, "ADJUST", reference_type="APPLE_IAP", digital_delta_microroo=2000000)
        self.entry(0, "ADJUST", reference_type="APPLE_IAP", digital_delta_microroo=-2000000)
        rows = self.page()["results"]
        self.assertEqual([row["category"] for row in rows],
                         ["adjusted", "purchased", "purchased", "transfer", "adjusted"])
        self.assertEqual(rows[0]["amount_roo"], "-2.000000")
        self.assertEqual(self.page(filter="spent")["results"], [])
        self.assertEqual([row["id"] for row in self.page(filter="earned")["results"]], [str(reward.pk)])

    def test_keyset_pagination_is_stable_and_bound_to_the_wallet_and_filter(self):
        ids = [str(self.entry(-1, "SPEND").pk) for _ in range(16)]
        Ledger.objects.filter(user=self.member).update(created_at=timezone.now())
        first = self.page()
        self.entry(-2, "SPEND")
        second = self.page(cursor=first["next_cursor"])
        last = self.page(cursor=second["next_cursor"])
        pages = [first, second, last]
        self.assertEqual([len(p["results"]) for p in pages], [5, 10, 1])
        self.assertEqual([r["id"] for p in pages for r in p["results"]], ids[::-1])
        self.assertIsNone(last["next_cursor"])
        for params in ({"cursor": "bad"}, {"filter": "unknown"},
                       {"cursor": first["next_cursor"], "filter": "spent"}):
            self.assertEqual(self.client.get(PATH, params).status_code, 400)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(PATH, {"cursor": first["next_cursor"]}).status_code, 400)
        self.assertEqual(self.page()["results"], [])
