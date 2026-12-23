"""Exercise pricing, signed events, transitions and rendered mail with no external IO."""
import hashlib
import hmac
import json
import time
from datetime import timedelta
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch
from uuid import uuid4

import stripe
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from shop import mail, operations, payments, store
from shop.catalogue import Conflict, current_pack
from shop.commerce_views import CheckoutInput, StoreView, parse
from shop.models import Cart, ProductVariant, ShopSettings


def item(sku="TEE", cents=4500, stock=4):
    revision = Obj(pk=1, name="Tee <script>", price_cents=cents, override_points=None)
    return Obj(sku=sku, size="M", colour="Black", available=stock,
               product=Obj(archived=False, published=revision))


def order():
    uid = uuid4()
    row = Obj(quantity=1, exchanges=[], snapshot={
        "name": "Tee <script>", "sku": "TEE", "quantity": 1,
        "cents": 4500, "points": 36, "size": "M", "colour": "Black",
    })
    lines = Mock()
    lines.all.return_value.order_by.return_value = [row]
    lines.all.return_value.__iter__ = Mock(return_value=iter([row]))
    return Obj(pk=uid, id=uid, buyer_id=4, email="person@example.test", method="stripe",
               total_cents=4500, total_points=36, session_id="cs_123", intent_id=None,
               payment="pending", paid_at=None, fulfilment="preparing", created_at=timezone.now(),
               review="", save=Mock(), lines=lines, cart_version=3, pickup={
                   "office": store.OFFICE, "hours": "Friday", "arrival": "Reception",
                   "contact": "admin@example.test",
               })


def session(o):
    return {"id": o.session_id, "object": "checkout.session", "mode": "payment",
            "status": "complete", "amount_total": 4500, "currency": "aud",
            "client_reference_id": str(o.pk), "metadata": {"shop_order": str(o.pk)},
            "payment_intent": "pi_123", "payment_status": "paid", "livemode": False}


class QuoteTests(SimpleTestCase):
    def setUp(self):
        self.cart = Cart(version=3, quantities={"TEE": 2, "CAP": 1})
        self.stock = {"TEE": item(), "CAP": item("CAP", 2500)}
        self.config = ShopSettings(hours="Friday", arrival="Reception", contact="team@example.test")

    def quote(self, pack=None):
        return store.quote(self.cart, self.stock, self.config, pack or current_pack())

    def test_mixed_cart_rounds_per_unit(self):
        original = self.quote()
        self.assertEqual((original["cents"], original["points"]), (11500, 92))
        self.assertEqual(original["errors"], [])
        self.stock["TEE"].available = 1
        self.assertIn("TEE", self.quote()["errors"][0])
        self.stock["CAP"].product.archived = True
        self.assertIn("CAP", self.quote()["errors"][0])
        self.assertIsNone(self.quote()["points"])

    def test_quote_changes_with_product_pack_promotion_and_pickup(self):
        initial = self.quote()["quote"]
        self.assertNotEqual(initial, self.quote({"amount_cents": 5000, "points": 50})["quote"])
        self.config.hours = "Monday"
        self.assertNotEqual(initial, self.quote()["quote"])
        self.config.hours = "Friday"
        self.stock["TEE"].product.published.override_points = 30
        self.assertEqual(self.quote()["points"], 80)
        self.assertNotEqual(initial, self.quote()["quote"])

    def test_reject_split_payment_and_browser_amount(self):
        valid = {"method": "points", "version": 2, "quote": "a" * 64}
        for data in [{**valid, "amount": 1}, {**valid, "method": "mixed"},
                     {**valid, "points": 0}, {**valid, "method": ["points", "stripe"]}]:
            with self.assertRaises(ValidationError):
                parse(CheckoutInput(data=data), Obj(data=data))
        self.assertEqual(parse(CheckoutInput(data=valid), Obj(data=valid))["fingerprint"], valid["quote"])

    @override_settings(SHOP_ENABLED=True)
    def test_member_view_requires_chat_session_even_with_account_bearer(self):
        from community_chat.authentication import CommunityChatAccountAuthentication
        self.assertEqual(StoreView.authentication_classes, (CommunityChatAccountAuthentication,))
        request = APIRequestFactory().get("/", HTTP_AUTHORIZATION="Bearer ordinary-account-token")
        with patch.object(StoreView, "throttle_classes", ()):
            self.assertIn(StoreView.as_view()(request).status_code, (401, 403))

    def test_no_anonymous_or_disabled_store(self):
        with patch.object(StoreView, "throttle_classes", ()), override_settings(SHOP_ENABLED=False):
            factory = APIRequestFactory()
            self.assertIn(StoreView.as_view()(factory.get("/")).status_code, [401, 403])
            request = factory.get("/")
            force_authenticate(request, user=Obj(is_active=True, is_authenticated=True))
            self.assertEqual(StoreView.as_view()(request).status_code, 404)

    def test_reservation_capture_collection_and_damaged_return(self):
        row = ProductVariant(sku="TEE", on_hand=3)
        row.save = Mock()
        for action, expected in [("hold", (3, 2, 0, 1)), ("capture", (3, 0, 2, 1)),
                                 ("collect", (1, 0, 0, 1))]:
            store.move(row, 2, action)
            self.assertEqual((row.on_hand, row.held, row.committed, row.available), expected)
        store.move(row, 1, "return")
        self.assertEqual(row.available, 2)
        with self.assertRaises(Conflict):
            store.move(row, 3, "hold")

    def test_exchanges_do_not_double_restock(self):
        rows = [Obj(quantity=3, snapshot={"sku": "M"}, exchanges=[{"to": "L", "quantity": 2}]),
                Obj(quantity=1, snapshot={"sku": "L"}, exchanges=[])]
        self.assertEqual(operations.quantities(rows), {"M": 1, "L": 3})


@override_settings(SHOP_STRIPE_WEBHOOK_SECRET="local-fixture", SHOP_STRIPE_LIVE=False,
                   SHOP_STRIPE_KEY="rk_test_synthetic", COMMUNITY_CHAT_FRONTEND_URL="https://chat.mlai.au")
class PaymentTests(SimpleTestCase):
    def test_stable_checkout_arguments_for_retry(self):
        o = order()
        params = payments.session_params(o)
        self.assertEqual(params, payments.session_params(o))
        self.assertEqual(params["line_items"][0]["price_data"]["unit_amount"], 4500)
        self.assertEqual(params["client_reference_id"], str(o.pk))
        self.assertNotIn("shipping_address_collection", params)
        self.assertNotIn("payment_method_types", params)
        self.assertTrue(params["success_url"].endswith("/shop/orders"))
        self.assertTrue(store.stripe_enabled())
        self.assertIsNotNone(payments.client().checkout.sessions)

    @patch("shop.payments.client")
    def test_missing_session_after_expiry_releases_once_and_preserves_cart(self, client):
        o = order()
        o.session_id = ""
        o.created_at -= timedelta(minutes=41)
        sessions = client.return_value.checkout.sessions
        sessions.list.return_value.auto_paging_iter.return_value = []
        cart = Cart(version=3, quantities={"TEE": 1})
        cart.save = Mock()
        row = ProductVariant(sku="TEE", on_hand=1, held=1)
        row.save = Mock()
        with (
            patch("shop.payments.Order.objects.select_for_update") as locked,
            patch("shop.payments.Cart.objects.select_for_update") as carts,
            patch("shop.payments.inventory", return_value={"TEE": row}),
            patch("shop.payments.release_missing_session", payments.release_missing_session.__wrapped__),
        ):
            locked.return_value.get.return_value = o
            carts.return_value.get.return_value = cart
            self.assertEqual(payments.sync_session(o, cancel=True), (o, None))
            payments.release_missing_session(o.pk)
        self.assertEqual((o.payment, row.held, cart.version), ("expired", 0, 4))
        self.assertEqual(cart.quantities, {"TEE": 1})
        sessions.create.assert_not_called()

    @patch("shop.payments.client")
    def test_recover_lost_response_and_do_not_release_on_partial_lookup(self, client):
        o = order()
        o.session_id = ""
        o.created_at -= timedelta(minutes=42)
        sessions = client.return_value.checkout.sessions
        pages = sessions.list.return_value
        found = dict(session(o), id="cs_original")
        pages.auto_paging_iter.return_value = [Mock(to_dict=lambda: session(order())),
                                               Mock(to_dict=lambda: found)]
        with patch("shop.payments.apply_session", return_value=o) as apply:
            payments.sync_session(o)
            apply.assert_called_once_with(o.pk, found)
        def partial():
            yield Mock(to_dict=lambda: session(order()))
            raise stripe.APIConnectionError("page unavailable")
        pages.auto_paging_iter.return_value = partial()
        with patch("shop.payments.release_missing_session") as release:
            with self.assertRaises(stripe.APIConnectionError):
                payments.sync_session(o)
            release.assert_not_called()
        sessions.create.assert_not_called()

    def test_missing_session_rechecks_expiry_and_racing_webhook_under_lock(self):
        o = order()
        o.session_id = ""
        o.created_at -= timedelta(minutes=12)
        with (patch("shop.payments.Order.objects.select_for_update") as locked,
              patch("shop.payments.settle_reservation") as settle):
            locked.return_value.get.return_value = o
            payments.release_missing_session.__wrapped__(o.pk)
            o.created_at -= timedelta(hours=1)
            o.session_id = "cs_recovered"
            payments.release_missing_session.__wrapped__(o.pk)
            settle.assert_not_called()

    def test_reject_inconsistent_payment_identifiers(self):
        o = order()
        self.assertTrue(payments.matches(o, session(o)))
        for key, value in [("id", "another"), ("amount_total", 10), ("currency", "usd"),
                           ("client_reference_id", "other"), ("livemode", True), ("metadata", {})]:
            self.assertFalse(payments.matches(o, {**session(o), key: value}))

    def test_real_stripe_signature_validated_before_routing(self):
        o = order()
        data = json.dumps({"id": "evt_123", "object": "event", "livemode": False,
                           "type": "checkout.session.completed", "data": {"object": session(o)}}).encode()
        now = int(time.time())
        digest = hmac.new(b"local-fixture", str(now).encode() + b"." + data, hashlib.sha256).hexdigest()
        signature = f"t={now},v1={digest}"
        with patch("shop.payments.apply_session") as apply:
            with self.assertRaises(stripe.SignatureVerificationError):
                payments.process_event(data + b" ", signature)
            apply.assert_not_called()
            payments.process_event(data, signature)
            apply.assert_called_once_with(o.id, session(o), "checkout.session.completed", "evt_123")

    def test_duplicate_settlement_and_confirmed_expiry(self):
        for outcome in ("paid", "expired", "unconfirmed"):
            o = order()
            data = session(o)
            if outcome != "paid":
                data.update(payment_status="unpaid", status="expired" if outcome == "expired" else "complete")
            cart = Cart(version=3, quantities={"TEE": 1})
            cart.save = Mock()
            row = ProductVariant(sku="TEE", on_hand=1, held=1)
            row.save = Mock()
            with (
                patch("shop.payments.Order.objects.select_for_update") as locked,
                patch("shop.payments.Cart.objects.select_for_update") as carts,
                patch("shop.payments.inventory", return_value={"TEE": row}),
                patch("shop.mail.enqueue") as enqueue,
            ):
                locked.return_value.get.return_value = o
                carts.return_value.get.return_value = cart
                for _ in range(2):
                    payments.apply_session.__wrapped__(o.id, data)
                self.assertEqual(row.committed, int(outcome == "paid"))
                self.assertEqual(row.held, int(outcome == "unconfirmed"))
                self.assertEqual(enqueue.call_count, int(outcome == "paid"))
                self.assertEqual(cart.quantities, {} if outcome == "paid" else {"TEE": 1})
                self.assertEqual(cart.version, 3 if outcome == "unconfirmed" else 4)

    @patch("shop.payments.transaction.atomic")
    @patch("shop.payments.PaymentEvent.objects.get_or_create", return_value=(None, True))
    @patch("shop.payments.Order.objects")
    @patch("shop.payments.client")
    def test_external_refund_before_payment_holds_fulfilment(self, provider, orders, events, atomic):
        o = order()
        orders.filter.return_value.values_list.return_value.first.return_value = None
        orders.select_for_update.return_value.get.return_value = o
        sessions = provider.return_value.checkout.sessions
        sessions.list.return_value.auto_paging_iter.return_value = [Mock(to_dict=lambda: session(o))]
        payments.review_external_refund("pi_123", "refund.created", "evt_early")
        sessions.list.assert_called_once_with({"payment_intent": "pi_123"})
        self.assertEqual(o.review, "Review external Stripe refund")
        with patch("shop.payments.settle_reservation") as settle:
            payments.apply_session.__wrapped__(o.pk, session(o))
            settle.assert_not_called()
        events.assert_called_once()

    def test_stripe_refund_confirms_exact_intent_before_restock(self):
        o = order()
        o.payment = "refund_pending"
        o.intent_id, o.refund_id = "pi_paid", None
        refund = {"id": "re_1", "payment_intent": "pi_paid", "currency": "aud", "amount": 4500,
                  "metadata": {"shop_order": str(o.pk)}, "status": "succeeded"}
        with patch("shop.payments.Order.objects.select_for_update") as locked, patch(
            "shop.payments.refund_stock"
        ) as stock:
            locked.return_value.get.return_value = o
            payments.apply_refund.__wrapped__(o.id, dict(refund, amount=1))
            stock.assert_not_called()
            self.assertTrue(o.review)
            o.review = ""
            payments.apply_refund.__wrapped__(o.id, refund)
            stock.assert_called_once_with(o)


class MailTests(SimpleTestCase):
    def test_retry_after_refund_only_queues_receipts(self):
        o = order()
        o.payment, o.paid_at, o.fulfilment = "refunded", timezone.now(), "ready"
        o.emails = Mock()
        o.emails.select_for_update.return_value.filter.return_value = [
            Obj(pk=1, kind="shop_receipt", status="failed", first_attempt=timezone.now()),
            Obj(pk=2, kind="shop_pickup_ready", status="failed", first_attempt=timezone.now()),
            Obj(pk=3, kind="shop_receipt", status="retry", first_attempt=timezone.now() - timedelta(hours=23)),
        ]
        actor = Mock()
        actor.has_perm.return_value = True
        with (patch("shop.operations.Order.objects.select_for_update") as locked,
              patch("shop.operations.audit") as audit):
            locked.return_value.get.return_value = o
            operations.operate.__wrapped__(actor, o.pk, {"action": "retry_email"})
            o.emails.filter.assert_called_once_with(pk__in=[1])
            audit.assert_called_once_with(actor, o, action="retry_email")
            with self.assertRaises(Conflict):
                operations.operate.__wrapped__(actor, o.pk, {"action": "collect"})
            actor.has_perm.return_value = False
            from rest_framework.exceptions import PermissionDenied
            with patch("shop.operations.is_mlai_admin_user", return_value=False):
                with self.assertRaises(PermissionDenied):
                    operations.operate.__wrapped__(actor, o.pk, {"action": "retry_email"})

    def test_receipt_and_pickup_are_distinct_and_html_escaped(self):
        o = order()
        o.paid_at = timezone.now()
        o.payment = "paid"
        for method, expected in [("stripe", "A$45.00"), ("points", "36 Roo Points")]:
            o.method = method
            receipt = mail.render(o, "shop_receipt")
            ready = mail.render(o, "shop_pickup_ready")
            self.assertNotEqual(receipt.subject, ready.subject)
            for body in [receipt.text, receipt.html, ready.text, ready.html]:
                for phrase in [expected, "121 King Street", "TEE", "Reception", "/shop/orders"]:
                    self.assertIn(phrase, body)
            self.assertNotIn("<script>", receipt.html)
            self.assertIn("wait", receipt.text.lower())

    def test_pickup_delivery_requires_still_ready(self):
        o = order()
        for status, payment, eligible in [
            ("preparing", "paid", False), ("ready", "paid", True), ("collected", "paid", False),
            ("ready", "refund_pending", False), ("ready", "refunded", False),
        ]:
            o.fulfilment, o.payment = status, payment
            self.assertEqual(mail.eligible(o, "shop_pickup_ready"), eligible)


class CheckoutContractTests(SimpleTestCase):
    @override_settings(SHOP_ENABLED=True)
    def test_points_debit_reuses_attempt_and_original_allocation(self):
        cart = Cart(version=5, quantities={"TEE": 1})
        cart.save = Mock()
        config = ShopSettings(sales_enabled=True)
        variant = item()
        variant.on_hand, variant.held, variant.committed, variant.save = 4, 0, 0, Mock()
        fingerprint = store.quote(cart, {"TEE": variant}, config, current_pack())["quote"]
        user = Obj(pk=1, email="person@example.test")
        o = order()
        o.cart_version, o.method, o.quote = 5, "points", fingerprint
        with (
            patch("shop.store.locked_cart", return_value=cart),
            patch("shop.store.inventory", return_value={"TEE": variant}),
            patch("shop.store.ShopSettings.objects.select_for_update") as configs,
            patch("shop.store.Order.objects.filter") as existing,
            patch("shop.store.Order.objects.create", return_value=o) as create,
            patch("shop.store.OrderLine.objects.create") as lines,
            patch("shop.store.PointsService.spend", return_value=(
                Obj(pk=5, purchased_delta_microroo=-12500000), True)) as debit,
            patch("shop.mail.enqueue") as queue,
        ):
            configs.return_value.filter.return_value.first.return_value = config
            existing.return_value.first.side_effect = [None, None, o]
            with self.assertRaises(Conflict):
                store.checkout.__wrapped__(user, 5, "stale", "points")
            for _ in range(2):
                self.assertEqual(store.checkout.__wrapped__(user, 5, fingerprint, "points").pk, o.pk)
            self.assertEqual(create.call_count, 1)
            self.assertEqual(lines.call_count, 1)
            self.assertEqual(variant.committed, 1)
            self.assertEqual(debit.call_count, 1)
            self.assertEqual(debit.call_args.kwargs["delta"], 36)
            self.assertEqual(debit.call_args.kwargs["source"], "MERCH")
            self.assertEqual(o.purchased_microroo, 12500000)
            self.assertEqual(cart.quantities, {})
            queue.assert_called_once_with(o, "shop_receipt")

    def test_pending_cart_retains_original_price(self):
        o = order()
        o.quote = "original"
        data = store.reserved_cart(o)
        self.assertEqual(data["quote"], "original")
        self.assertEqual(data["lines"][0]["cents"], 4500)
        self.assertFalse(data["errors"])

    def test_retry_reuses_one_payload_and_idempotency_key(self):
        from system_email.transport_resend import SystemEmailRetryable
        o = order()
        o.paid_at = timezone.now()
        o.payment = "paid"
        row = Obj(order=o, order_id=o.pk, kind="shop_receipt", status="queued",
                  attempts=0, first_attempt=None, next_attempt=timezone.now(), payload={}, save=Mock())
        with (
            patch("shop.mail.transaction.atomic"),
            patch("shop.mail.OrderEmail.objects.select_for_update") as locked,
            patch("shop.mail.api.send", side_effect=[SystemEmailRetryable("timeout"), None]) as send,
        ):
            locked.return_value.select_related.return_value.get.return_value = row
            mail.deliver(1)
            self.assertEqual(row.status, "retry")
            row.next_attempt = timezone.now()
            mail.deliver(1)
            mail.deliver(1)
            self.assertEqual(row.status, "sent")
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
            self.assertEqual(send.call_args.kwargs["idempotency_key"], f"shop/{o.pk}/shop_receipt")

    def test_order_capabilities_grant_handover_to_mlai_admins_and_keep_refunds_separate(self):
        from rest_framework.exceptions import PermissionDenied
        from shop.commerce_views import AdminOrdersView

        member = Mock()
        member.has_perm.return_value = False
        with patch("shop.operations.is_mlai_admin_user", return_value=False):
            self.assertEqual(operations.capabilities(member), {"handover": False, "refund": False})
            for action in ("ready", "collect", "refund", "exchange", "retry_email"):
                with self.assertRaises(PermissionDenied):
                    operations.operate.__wrapped__(member, uuid4(), {"action": action})
            with self.assertRaises(PermissionDenied):
                AdminOrdersView().get(Obj(user=member))

        committee = Mock()
        committee.has_perm.return_value = False
        with patch("shop.operations.is_mlai_admin_user", return_value=True):
            self.assertEqual(operations.capabilities(committee), {"handover": True, "refund": False})
            with self.assertRaises(PermissionDenied):
                operations.operate.__wrapped__(committee, uuid4(), {"action": "refund"})
            with patch("shop.commerce_views.Order.objects.all"), patch(
                "shop.commerce_views.orders", return_value=[]
            ):
                response = AdminOrdersView().get(Obj(user=committee))
                self.assertEqual(response.data, {"orders": [], "handover": True, "refund": False})

        refund_staff = Mock()
        refund_staff.has_perm.side_effect = lambda perm: perm == "shop.change_paymentevent"
        with patch("shop.operations.is_mlai_admin_user", return_value=False):
            self.assertEqual(operations.capabilities(refund_staff), {"handover": False, "refund": True})

    def test_admin_orders_http_gate_enforces_verified_admin_and_flag(self):
        from rest_framework.test import APIRequestFactory, force_authenticate
        from shop.commerce_views import AdminOrdersView

        def call(role, *, active=True, verified=True, has_refund=False):
            user = Mock(is_authenticated=True, is_active=active, pk=7)
            user.has_perm.side_effect = lambda perm: has_refund and perm == "shop.change_paymentevent"
            request = APIRequestFactory().get("/")
            force_authenticate(request, user=user)
            with (
                patch.object(AdminOrdersView, "throttle_classes", ()),
                patch("community_chat.admin_access.has_verified_installation", return_value=verified),
                patch("roo.permissions.mlai_admin_role", return_value=role),
                patch("shop.commerce_views.Order.objects.all"),
                patch("shop.commerce_views.orders", return_value=[]),
            ):
                return AdminOrdersView.as_view(http_method_names=["get", "head", "options"])(request)

        for role in ("committee", "admin", "superuser"):
            with self.subTest(role=role):
                response = call(role, has_refund=(role == "superuser"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["handover"], True)
                self.assertEqual(response.data["refund"], role == "superuser")
                self.assertEqual(response["Cache-Control"], "no-store")

        self.assertEqual(call(None).status_code, 403)
        self.assertEqual(call("committee", active=False).status_code, 403)
        self.assertEqual(call("committee", verified=False).status_code, 403)
        with override_settings(SHOP_ADMIN_ENABLED=False):
            self.assertEqual(call("superuser", has_refund=True).status_code, 403)


class AccountBoundaryTests(SimpleTestCase):
    @override_settings(SHOP_ENABLED=True)
    def test_order_and_resume_queries_always_bind_the_account(self):
        from shop.commerce_views import OrdersView, ResumeView
        request = Obj(user=Obj(pk=45))
        with patch("shop.commerce_views.Order.objects.filter") as rows, patch(
            "shop.commerce_views.orders", return_value=[]
        ):
            OrdersView().get(request)
            rows.assert_called_once_with(buyer=request.user)
        with patch("shop.commerce_views.get_object_or_404") as lookup, patch(
            "shop.commerce_views.checkout_response"
        ):
            pk = uuid4()
            ResumeView().post(request, pk, "cancel")
            self.assertEqual(lookup.call_args.kwargs, {"buyer": request.user, "method": "stripe", "pk": pk})

    def test_unpublished_image_query_includes_live_revision_check(self):
        from django.db.models import F
        from shop.commerce_views import PhotoView
        with patch("shop.commerce_views.get_object_or_404", return_value=Obj(thumbnail="QQ==")) as lookup:
            response = PhotoView().get(Obj(), uuid4(), "thumbnail")
            self.assertEqual(response.content, b"A")
            self.assertEqual(lookup.call_args.kwargs["revision__product__published_id"], F("revision_id"))
            self.assertFalse(lookup.call_args.kwargs["revision__product__archived"])
            query = lookup.call_args.args[0].filter(**lookup.call_args.kwargs).query
            columns = {clause.lhs.target.column for clause in query.where.children}
            self.assertEqual(columns, {"id", "archived", "published_id"})

    def test_order_admin_methods_are_distinct(self):
        from django.urls import resolve
        path = "/api/v1/community-chat/admin/shop/orders/"
        self.assertNotIn("post", resolve(path).func.initkwargs["http_method_names"])
        self.assertNotIn("get", resolve(path + str(uuid4()) + "/").func.initkwargs["http_method_names"])


class WorkerTests(SimpleTestCase):
    def test_shop_worker_participates_in_writer_shutdown_and_supports_external_db(self):
        from pathlib import Path
        import yaml

        root = Path(__file__).resolve().parents[2]
        worker = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]["shop-worker"]
        self.assertEqual(worker["profiles"], ["shop"])
        self.assertEqual(worker["environment"]["RUN_MIGRATIONS_ON_START"], "0")
        self.assertIn("run_periodic_command reconcile_shop", worker["command"])
        self.assertIn("shop-worker:", (root / "docker-compose.external-db.yml").read_text())
        runtime = (root / "scripts/runtime-services.sh").read_text()
        self.assertIn("shop_runtime_services=(shop-worker)", runtime)
        self.assertIn('"${shop_runtime_services[@]}"', runtime.split("all_runtime_writer_services=(")[1])
        script = (root / "deploy.sh").read_text()
        self.assertIn("read_env_value SHOP_ENABLED", script)
        self.assertIn("read_env_value SHOP_WORKER_ENABLED", script)
