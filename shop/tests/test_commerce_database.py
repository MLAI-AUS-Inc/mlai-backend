"""PostgreSQL rehearsal. No real purchases, email or provider calls."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.exceptions import PermissionDenied

from core.models import User
from roo.models import Ledger, PointsAccount, PointsAdmin
from shop import mail, operations, payments, store
from shop.catalogue import Conflict, ProductInput, prepare_photos, save_product
from shop.commerce_views import orders
from shop.models import Cart, Order, OrderEmail, PaymentEvent, ProductVariant, ShopSettings
from shop.tests.test_catalogue_unit import product_fields, upload
from shop.tests.test_commerce_unit import session

enabled = override_settings(SHOP_ENABLED=True, SHOP_ADMIN_ENABLED=True, SHOP_STRIPE_LIVE=False,
                            SHOP_STRIPE_KEY="rk_test_synthetic", SHOP_STRIPE_WEBHOOK_SECRET="fixture")


def member(name):
    user = User.objects.create_user(name + "@example.test")
    PointsAccount.objects.update_or_create(user=user, defaults={
        "balance": 42, "earned_balance": 31, "purchased_topup_balance": 11,
        "microroo_initialized": True, "balance_microroo": 42000000,
        "earned_balance_microroo": 31000000, "purchased_topup_balance_microroo": 11000000,
    })
    store.edit_cart(user, 0, "TEE-M", 1)
    summary = store.store_data(user)["cart"]
    return user, summary["version"], summary["quote"]


def catalogue():
    actor = User.objects.create_user("staff@example.test")
    actor.is_superuser = True
    actor.save(update_fields=["is_superuser"])
    ShopSettings.objects.create(hours="Friday", arrival="Reception", contact="test@example.test",
                                sales_enabled=True)
    product = ProductInput(data=product_fields(options=[
        dict(sku="TEE-M", size="M", colour="Black", opening=1),
        dict(sku="TEE-L", size="L", colour="Black", opening=1),
    ]))
    product.is_valid(raise_exception=True)
    data = product.validated_data
    prepare_photos(data["photos"], {"photo_0": upload()})
    save_product(actor, uuid4(), data)
    return actor


@enabled
class CommerceTests(TestCase):
    def setUp(self):
        self.actor = catalogue()
        self.args = member("buyer")
        self.user = self.args[0]

    def test_single_points_charge_collection_return_and_original_buckets(self):
        order = store.checkout(*self.args, "points")
        self.assertEqual(store.checkout(*self.args, "points").pk, order.pk)
        self.assertEqual(PointsAccount.objects.get(user=self.user).balance, 6)
        self.assertEqual(Ledger.objects.filter(reference_id=order.pk, kind="SPEND").count(), 1)
        self.assertEqual(order.purchased_microroo, 11000000)
        with self.assertRaises(PermissionDenied):
            operations.operate(self.user, order.pk, {"action": "ready"})
        operations.operate(self.actor, order.pk, {"action": "ready"})
        with self.assertRaises(Conflict):
            operations.operate(self.actor, order.pk, {"action": "ready"})
        self.assertEqual(order.emails.count(), 2)
        operations.operate(self.actor, order.pk, {"action": "collect"})
        with self.assertRaises(Conflict):
            operations.operate(self.actor, order.pk, {"action": "collect"})
        self.assertEqual(ProductVariant.objects.get(sku="TEE-M").on_hand, 0)
        refund = {"action": "refund", "reason": "Returned in good condition", "sellable": {"TEE-M": 1}}
        operations.operate(self.actor, order.pk, refund)
        with self.assertRaises(Conflict):
            operations.operate(self.actor, order.pk, refund)
        self.assertEqual(ProductVariant.objects.get(sku="TEE-M").available, 1)
        restored = PointsAccount.objects.get(user=self.user)
        self.assertEqual((restored.earned_balance, restored.purchased_topup_balance), (31, 11))
        self.assertEqual(orders(Order.objects.all(), staff=True)[0]["history"][-1]["action"], "refund")

    def test_points_failure_rolls_back_every_line_and_preserves_cart(self):
        store.edit_cart(self.user, 1, "TEE-L", 1)
        quote = store.store_data(self.user)["cart"]
        with self.assertRaises(Conflict):
            store.checkout(self.user, 2, quote["quote"], "points")
        self.assertFalse(Order.objects.exists())
        self.assertFalse(ProductVariant.objects.filter(committed__gt=0).exists())
        self.assertEqual(len(Cart.objects.get(buyer=self.user).quantities), 2)

    def test_delayed_stripe_success_during_pause_and_duplicate_webhook(self):
        order = store.checkout(*self.args, "stripe")
        self.assertEqual(ProductVariant.objects.get(sku="TEE-M").held, 1)
        with self.assertRaises(Conflict):
            store.checkout(*self.args, "points")
        ShopSettings.objects.update(sales_enabled=False)
        data = dict(session(order), id="cs_test")
        payments.apply_session(order.pk, dict(data, payment_status="unpaid"))
        for _ in range(2):
            payments.apply_session(order.pk, data, "checkout.session.async_payment_succeeded", "evt_1")
        self.assertEqual(PaymentEvent.objects.count(), 1)
        self.assertEqual(OrderEmail.objects.count(), 1)
        self.assertEqual(ProductVariant.objects.get(sku="TEE-M").committed, 1)
        self.assertEqual(Cart.objects.get(buyer=self.user).quantities, {})
        operations.operate(self.actor, order.pk, {"action": "refund", "sellable": {"TEE-M": 0},
                                                  "reason": "Damaged"})
        with self.assertRaises(Conflict):
            operations.operate(self.actor, order.pk, {"action": "ready"})
        for _ in range(2):
            payments.apply_refund(order.pk, {"id": "re_1", "payment_intent": "pi_123",
                "amount": 4500, "currency": "aud", "status": "succeeded",
                "metadata": {"shop_order": str(order.pk)}})
        self.assertEqual(ProductVariant.objects.get(sku="TEE-M").on_hand, 0)

    def test_refund_allows_only_failed_receipt_retry(self):
        order = store.checkout(*self.args, "points")
        operations.operate(self.actor, order.pk, {"action": "ready"})
        order.emails.update(status="failed")
        operations.operate(self.actor, order.pk, {"action": "refund", "reason": "Cancelled",
                                                  "sellable": {"TEE-M": 1}})
        record = orders(Order.objects.filter(pk=order.pk), staff=True)[0]
        self.assertEqual([m["kind"] for m in record["emails"] if m["retryable"]], ["shop_receipt"])
        operations.operate(self.actor, order.pk, {"action": "retry_email"})
        self.assertEqual(order.emails.get(kind="shop_receipt").status, "queued")
        self.assertEqual(order.emails.get(kind="shop_pickup_ready").status, "failed")
        with self.assertRaises(Conflict):
            operations.operate(self.actor, order.pk, {"action": "retry_email"})

    def test_unpaid_expiry_restores_cart_and_allows_new_attempt(self):
        order = store.checkout(*self.args, "stripe")
        with self.assertRaises(Conflict):
            store.edit_cart(self.user, 1, "TEE-M", 0)
        expiry = dict(session(order), id="cs_expired", payment_status="unpaid", status="expired")
        for _ in range(2):
            payments.apply_session(order.pk, expiry)
        cart = store.store_data(self.user)["cart"]
        self.assertEqual(cart["version"], 2)
        self.assertEqual(cart["lines"][0]["available"], 1)
        self.assertEqual(store.checkout(self.user, 2, cart["quote"], "points").payment, "paid")

    @patch("shop.mail.api.send")
    def test_stale_notification_is_suppressed_and_receipt_sent_once(self, send):
        order = store.checkout(*self.args, "points")
        operations.operate(self.actor, order.pk, {"action": "ready"})
        operations.operate(self.actor, order.pk, {"action": "collect"})
        for _ in range(2):
            for row in order.emails.all():
                mail.deliver(row.pk)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], "shop_receipt")
        self.assertEqual(order.emails.get(kind="shop_pickup_ready").status, "suppressed")

    def test_exchange_records_current_stock_without_rewriting_original(self):
        order = store.checkout(*self.args, "points")
        operations.operate(self.actor, order.pk, {"action": "ready"})
        order = operations.operate(self.actor, order.pk, {"action": "collect"})
        event = {"action": "exchange", "to": "TEE-L", "sku": "TEE-M", "quantity": 1,
                 "sellable_return": True, "reason": "Size", "expected": order.updated_at.isoformat()}
        operations.operate(self.actor, order.pk, event)
        with self.assertRaises(Conflict):
            operations.operate(self.actor, order.pk, event)
        self.assertEqual(order.lines.get().snapshot["sku"], "TEE-M")
        self.assertEqual(operations.quantities(order.lines.all()), {"TEE-L": 1})
        self.assertEqual(ProductVariant.objects.get(sku="TEE-M").available, 1)
        self.assertEqual(ProductVariant.objects.get(sku="TEE-L").available, 0)

    def test_committee_admin_can_handle_orders_but_cannot_refund(self):
        order = store.checkout(*self.args, "points")
        committee = User.objects.create_user("committee@example.test")
        PointsAdmin.objects.create(
            slack_user_id="U_COMMITTEE_SHOP", user=committee, role="committee", is_active=True,
        )
        admin = User.objects.create_user("admin@example.test")
        PointsAdmin.objects.create(
            slack_user_id="U_ADMIN_SHOP", user=admin, role="admin", is_active=True,
        )
        inactive_role = User.objects.create_user("former@example.test")
        PointsAdmin.objects.create(
            slack_user_id="U_FORMER_SHOP", user=inactive_role, role="committee", is_active=False,
        )
        inactive_user = User.objects.create_user("disabled@example.test")
        inactive_user.is_active = False
        inactive_user.save(update_fields=["is_active"])
        PointsAdmin.objects.create(
            slack_user_id="U_DISABLED_SHOP", user=inactive_user, role="admin", is_active=True,
        )

        self.assertEqual(operations.capabilities(committee), {"handover": True, "refund": False})
        self.assertEqual(operations.capabilities(admin), {"handover": True, "refund": False})
        self.assertEqual(operations.capabilities(inactive_role), {"handover": False, "refund": False})
        self.assertEqual(operations.capabilities(inactive_user), {"handover": False, "refund": False})

        operations.operate(committee, order.pk, {"action": "ready"})
        order.emails.filter(kind="shop_pickup_ready").update(status="failed")
        operations.operate(admin, order.pk, {"action": "retry_email"})
        self.assertEqual(order.emails.get(kind="shop_pickup_ready").status, "queued")
        order = operations.operate(committee, order.pk, {"action": "collect"})
        operations.operate(admin, order.pk, {
            "action": "exchange", "to": "TEE-L", "sku": "TEE-M", "quantity": 1,
            "sellable_return": True, "reason": "Size", "expected": order.updated_at.isoformat(),
        })
        for actor in (committee, admin):
            with self.assertRaises(PermissionDenied):
                operations.operate(actor, order.pk, {
                    "action": "refund", "reason": "Returned", "sellable": {"TEE-L": 1},
                })
        for denied in (inactive_role, inactive_user):
            with self.assertRaises(PermissionDenied):
                operations.operate(denied, order.pk, {"action": "ready"})


@enabled
class LastUnitTests(TransactionTestCase):
    def test_two_methods_compete_for_one_medium(self):
        catalogue()
        entrants = [(member("a"), "stripe"), (member("b"), "points")]
        barrier = Barrier(2)

        def buy(args):
            try:
                barrier.wait(timeout=10)
                return store.checkout(*args[0], args[1]).method
            except Conflict:
                return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(buy, entrants))
        self.assertEqual(outcomes.count("conflict"), 1)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(ProductVariant.objects.get(sku="TEE-M").available, 0)
