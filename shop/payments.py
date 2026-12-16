"""Only signed Stripe events or authenticated provider reads can settle a reservation."""
from datetime import datetime, timedelta
from uuid import UUID

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Cart, Order, PaymentEvent
from .operations import quantities, refund_stock
from .store import inventory, move, settle, stripe_enabled

SESSION_LIFETIME = timedelta(minutes=40)
MINIMUM_SESSION_LIFETIME = timedelta(minutes=30)
SESSION_EVENTS = {
    "checkout.session.completed", "checkout.session.async_payment_succeeded",
    "checkout.session.expired", "checkout.session.async_payment_failed",
}
REFUND_EVENTS = {"refund.created", "refund.updated", "refund.failed"}


def client():
    if not stripe_enabled():
        raise ValueError("Shop payments are disabled.")
    return stripe.StripeClient(settings.SHOP_STRIPE_KEY, max_network_retries=1,
                               http_client=stripe.RequestsClient(timeout=10)).v1


def session_params(order):
    link = settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + "/shop/"
    suffix = "".join(chr(97 + int(c, 16)) for c in order.id.hex[:8])
    items = []
    for line in order.lines.all().order_by("pk"):
        item = line.snapshot
        name = " · ".join(filter(None, (item["name"], item["size"], item["colour"])))
        items.append({"quantity": line.quantity, "price_data": {
            "currency": "aud", "unit_amount": item["cents"],
            "product_data": {"name": name, "metadata": {"sku": item["sku"]}},
        }})
    return {
        "mode": "payment", "line_items": items, "adaptive_pricing": {"enabled": False},
        "success_url": link + "orders", "cancel_url": link + "cart",
        "customer_email": order.email, "client_reference_id": str(order.id),
        "metadata": {"shop_order": str(order.id)}, "integration_identifier": f"mlai_shop_{suffix}",
        "payment_intent_data": {"metadata": {"shop_order": str(order.id)}},
        "expires_at": int((order.created_at + SESSION_LIFETIME).timestamp()),
    }


def matches(order, session):
    return (
        session.get("id") and (not order.session_id or order.session_id == session["id"])
        and session.get("mode") == "payment" and session.get("currency") == "aud"
        and session.get("client_reference_id") == str(order.pk)
        and (session.get("metadata") or {}).get("shop_order") == str(order.pk)
        and session.get("amount_total") == order.total_cents
        and session.get("livemode") is settings.SHOP_STRIPE_LIVE
    )


def mark_review(order, reason):
    order.review = reason
    order.save(update_fields=["review", "updated_at"])


@transaction.atomic
def apply_session(pk, session, kind="sync", event_id=None):
    order = Order.objects.select_for_update().get(pk=pk, method="stripe")
    if event_id and not PaymentEvent.objects.get_or_create(
        event_id=event_id, defaults={"order": order, "kind": kind}
    )[1]:
        return order
    if not matches(order, session):
        mark_review(order, "Stripe session details do not match the order")
        return order
    if order.payment != "pending":
        if order.payment == "expired" and session.get("payment_status") == "paid":
            mark_review(order, "Payment after expiry")
        return order
    order.session_id = session["id"]
    paid = session.get("payment_status") == "paid" and session.get("status") == "complete"
    release = session.get("payment_status") == "unpaid" and (
        session.get("status") == "expired" or kind == "checkout.session.async_payment_failed"
    )
    if order.review or not (paid or release):
        # A missing asynchronous failure notification must never silently free stock.
        if not order.review and timezone.now() - order.created_at > timedelta(days=7):
            mark_review(order, "Check unresolved Stripe payment with the provider")
        order.save()
        return order
    if paid:
        if not session.get("payment_intent"):
            mark_review(order, "Missing payment reference")
            return order
        order.intent_id = session["payment_intent"]
    return settle_reservation(order, paid)


def settle_reservation(order, paid):
    """Caller holds the order lock and has verified the provider outcome."""
    cart = Cart.objects.select_for_update().get(buyer_id=order.buyer_id)
    counts = quantities(order.lines.all())
    rows = inventory(counts, lock=True)
    for sku, count in counts.items():
        move(rows[sku], count, "capture" if paid else "release")
    settle(order, cart, paid)
    return order


@transaction.atomic
def release_missing_session(pk):
    order = Order.objects.select_for_update().get(pk=pk, method="stripe")
    # A webhook or another worker may have recorded the session during the scan.
    if (order.payment != "pending" or order.review or order.session_id
            or timezone.now() < order.created_at + SESSION_LIFETIME):
        return order
    return settle_reservation(order, False)


def recover_session(sessions, order):
    """Read the entire closed creation window. A failed page never frees stock."""
    reference = str(order.pk)
    window = {
        "gte": int((order.created_at - timedelta(minutes=5)).timestamp()),
        "lte": int((order.created_at + SESSION_LIFETIME).timestamp()),
    }
    found = None
    for candidate in sessions.list({"created": window, "limit": 100}).auto_paging_iter():
        data = candidate.to_dict()
        if (data.get("client_reference_id") != reference
                and (data.get("metadata") or {}).get("shop_order") != reference):
            continue
        if found is not None:
            raise ValueError("Multiple Stripe sessions reference this order.")
        found = data
    return found


def sync_session(order, cancel=False):
    """Retry an interrupted create with exactly the same key and immutable arguments."""
    if order.payment != "pending" or order.method != "stripe" or order.review:
        return order, None
    sessions = client().checkout.sessions
    if order.session_id:
        session = sessions.retrieve(order.session_id).to_dict()
    elif timezone.now() >= order.created_at + SESSION_LIFETIME - MINIMUM_SESSION_LIFETIME:
        # Stripe no longer accepts a new session with the original expiration.
        # Never extend it under the same key or assume a lost response was a failure.
        session = recover_session(sessions, order)
        if session is None:
            return release_missing_session(order.pk), None
    else:
        session = sessions.create(session_params(order), options={
            "idempotency_key": f"shop/session/{order.pk}",
        }).to_dict()
    order = apply_session(order.pk, session)
    if cancel and not order.review and order.payment == "pending" and session["status"] == "open":
        # A racing payment can make expire fail. Keep the hold until the next verified read.
        session = sessions.expire(order.session_id).to_dict()
        order = apply_session(order.pk, session)
    url = session.get("url") if session.get("status") == "open" and not order.review else None
    return order, url if order.payment == "pending" and not cancel else None


@transaction.atomic
def apply_refund(pk, refund, kind="sync", event_id=None):
    order = Order.objects.select_for_update().get(pk=pk, method="stripe")
    if event_id and not PaymentEvent.objects.get_or_create(
        event_id=event_id, defaults={"order": order, "kind": kind}
    )[1]:
        return
    if order.payment == "refunded" and order.refund_id == refund["id"]:
        return
    if (order.payment != "refund_pending" or not order.intent_id
            or refund.get("payment_intent") != order.intent_id or refund.get("currency") != "aud"
            or refund.get("amount") != order.total_cents
            or (refund.get("metadata") or {}).get("shop_order") != str(pk)
            or order.refund_id and refund["id"] != order.refund_id):
        mark_review(order, "Review Stripe refund details")
        return
    order.refund_id = refund["id"]
    if refund["status"] == "succeeded" and not order.review:
        refund_stock(order)
    else:
        if refund["status"] in {"failed", "canceled", "requires_action"}:
            order.review = "Stripe refund requires attention"
        order.save()


def sync_refund(order):
    refunds = client().refunds
    if order.refund_id:
        refund = refunds.retrieve(order.refund_id)
    else:
        if timezone.now() - datetime.fromisoformat(order.refund_plan["requested"]) >= timedelta(hours=23):
            mark_review(order, "Check Stripe before retrying the refund")
            return
        refund = refunds.create({
            "payment_intent": order.intent_id, "amount": order.total_cents,
            "metadata": {"shop_order": str(order.id)},
        }, options={"idempotency_key": f"shop/refund/{order.pk}"})
    apply_refund(order.pk, refund.to_dict())


def review_external_refund(intent, kind, event_id):
    # The Dashboard may refund a charge before the paid webhook records its
    # intent locally. Resolve the provider reference before locking the order.
    pk = Order.objects.filter(intent_id=intent, method="stripe").values_list("pk", flat=True).first()
    if pk is None:
        sessions = client().checkout.sessions.list({"payment_intent": intent})
        for item in sessions.auto_paging_iter():
            data = item.to_dict()
            reference = (data.get("metadata") or {}).get("shop_order")
            if reference and data.get("payment_intent") == intent:
                pk = UUID(reference)
                break
    if pk is None:
        return  # An unrelated charge in the same Stripe account.
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=pk, method="stripe")
        if not PaymentEvent.objects.get_or_create(
            event_id=event_id, defaults={"order": order, "kind": kind}
        )[1]:
            return
        if order.payment != "refunded" and not order.review:
            mark_review(order, "Review external Stripe refund")


def process_event(body, signature):
    secret = settings.SHOP_STRIPE_WEBHOOK_SECRET
    if not secret:
        raise ValueError("Missing signing secret")
    event = stripe.Webhook.construct_event(body, signature, secret).to_dict()
    kind = event["type"]
    if event.get("livemode") is not settings.SHOP_STRIPE_LIVE:
        raise ValueError("Wrong Stripe environment")
    if kind not in SESSION_EVENTS | REFUND_EVENTS:
        return
    data = event["data"]["object"]
    reference = (data.get("metadata") or {}).get("shop_order")
    if not reference:
        if kind in REFUND_EVENTS and data.get("payment_intent"):
            review_external_refund(data["payment_intent"], kind, event["id"])
        return
    pk = UUID(reference)
    if kind in SESSION_EVENTS:
        apply_session(pk, data, kind, event["id"])
    else:
        apply_refund(pk, data, kind, event["id"])
