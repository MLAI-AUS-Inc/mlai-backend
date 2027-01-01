"""Locked fulfilment transitions, stock movements and full reversals."""
from collections import Counter

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from roo.permissions import is_mlai_admin_user
from roo.services import PointsService
from .catalogue import Conflict
from .mail import enqueue, retryable
from .models import Order, ShopAuditEvent
from .store import inventory, move


def capabilities(actor):
    return {
        "handover": actor.has_perm("shop.change_order") or is_mlai_admin_user(actor),
        "refund": actor.has_perm("shop.change_paymentevent"),
    }


def audit(actor, order, action, **details):
    ShopAuditEvent.objects.create(actor=actor, action=action, details={"order": str(order.pk), **details})


def quantities(lines):
    result = Counter()
    for line in lines:
        sku = line.snapshot["sku"]
        result[sku] += line.quantity
        for event in line.exchanges:
            result[sku] -= event["quantity"]
            result[event["to"]] += event["quantity"]
    return dict(+result)


def refund_stock(order):
    counts = quantities(order.lines.all())
    stock = inventory(counts, lock=True)
    for sku, count in counts.items():
        row = stock[sku]
        sellable = order.refund_plan["sellable"][sku]
        if order.fulfilment == "collected":
            move(row, sellable, "return")
        else:
            move(row, count, "uncommit")
            move(row, count - sellable, "remove")
    order.payment = "refunded"
    order.review = ""
    order.save()


def exchange(order, actor, data):
    if order.fulfilment != "collected":
        raise Conflict("Only collected orders can be exchanged.")
    sku, target, count = data.get("sku"), data.get("to"), data.get("quantity")
    if not sku or not target or target == sku or not count or "sellable_return" not in data:
        raise ValidationError("Choose a return condition and a different option.")
    line = next((x for x in order.lines.all() if x.snapshot["sku"] == sku), None)
    if not line or count > line.quantity - sum(e["quantity"] for e in line.exchanges):
        raise Conflict("This quantity has already been exchanged.")
    stock = inventory([sku, target], lock=True)
    if target not in stock or stock[sku].product_id != stock[target].product_id:
        raise ValidationError("Choose a replacement from the same product.")
    move(stock[target], count, "remove")
    if data["sellable_return"]:
        move(stock[sku], count, "return")
    line.exchanges.append({"to": target, "quantity": count, "at": timezone.now().isoformat()})
    line.save(update_fields=["exchanges"])
    audit(actor, order, **data)


@transaction.atomic
def operate(actor, pk, data):
    action = data["action"]
    if not capabilities(actor)["refund" if action == "refund" else "handover"]:
        raise PermissionDenied()
    order = Order.objects.select_for_update().get(pk=pk)
    if data.get("expected") and data["expected"] != order.updated_at.isoformat():
        raise Conflict("This order changed. Check its current status.")
    if action == "retry_email":
        rows = order.emails.select_for_update().filter(status__in=("failed", "retry"))
        ids = [row.pk for row in rows if retryable(order, row)]
        if not ids or not order.emails.filter(pk__in=ids).update(
            status="queued", next_attempt=timezone.now(),
        ):
            raise Conflict("No eligible failed deliveries to retry.")
        order.save(update_fields=["updated_at"])
        audit(actor, order, **data)
        return order
    if order.payment != "paid" or order.review:
        raise Conflict("This order cannot be changed. Check its current status.")
    if action == "ready" and order.fulfilment == "preparing":
        order.fulfilment = "ready"
        enqueue(order, "shop_pickup_ready")
    elif action == "collect" and order.fulfilment == "ready":
        quantities_by_sku = quantities(order.lines.all())
        stock = inventory(quantities_by_sku, lock=True)
        for sku, count in quantities_by_sku.items():
            move(stock[sku], count, "collect")
        order.fulfilment = "collected"
    elif action == "refund" and data.get("reason"):
        counts = quantities(order.lines.all())
        returns = data.get("sellable", {})
        if counts.keys() != returns.keys() or any(
            type(n) is not int or not 0 <= n <= counts[sku] for sku, n in returns.items()
        ):
            raise ValidationError("Confirm the number of sellable units in hand for every SKU.")
        order.refund_plan = {"sellable": returns, "requested": timezone.now().isoformat()}
        order.payment = "refund_pending"
        if order.method == "points":
            PointsService.refund(
                original_spend_id=order.ledger_id,
                user=order.buyer, delta=order.total_points, source="MERCH",
                description=f"MLAI shop reversal {order.pk}", created_by_slack_id=None,
                idempotency_key=f"shop:{order.pk}:refund", reference_type="SHOP_ORDER",
                reference_id=str(order.pk), purchased_delta_microroo=order.purchased_microroo,
                reverse_lifetime_spent=True,
            )
            refund_stock(order)
    elif action == "exchange" and data.get("reason"):
        if data.get("expected") != order.updated_at.isoformat():
            raise Conflict("Review the latest order before exchanging items.")
        exchange(order, actor, data)
        order.save()
        return order
    else:
        raise Conflict("Check the order status and provide a reason for returns.")
    order.save()
    audit(actor, order, **data)
    return order
