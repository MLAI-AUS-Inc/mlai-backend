"""Transactional outbox. The worker sends only committed orders through system_email."""
from dataclasses import asdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from system_email import api
from system_email.layouts import render_transactional_email
from system_email.render import RenderedEmail
from system_email.transport_resend import SystemEmailRejected
from .models import OrderEmail


def enqueue(order, kind):
    OrderEmail.objects.get_or_create(order=order, kind=kind, defaults={"next_attempt": timezone.now()})


def charge(method, cents, points):
    if method == "points":
        return f"{points} Roo Points"
    return f"A${cents // 100}.{cents % 100:02d}"


def render(order, kind):
    ready = kind == "shop_pickup_ready"
    title = "Your MLAI order is ready for pickup" if ready else "Your MLAI shop receipt"
    link = settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/") + "/shop/orders"
    date = order.paid_at.astimezone(ZoneInfo("Australia/Melbourne")).date()
    paragraphs = [f"Order {order.pk}", f"Paid on {date.isoformat()} via "
                  + ("Stripe" if order.method == "stripe" else "Roo Points")]
    for row in order.lines.all().order_by("pk"):
        item = row.snapshot
        name = " · ".join(filter(None, (item["name"], item["size"], item["colour"])))
        amount = charge(order.method, item["cents"] * row.quantity, (item["points"] or 0) * row.quantity)
        unit = charge(order.method, item["cents"], item["points"])
        paragraphs.append(f"{row.quantity} × {name} ({item['sku']}) at {unit} each · {amount}")
    location = order.pickup
    paragraphs.extend([
        "Total paid · " + charge(order.method, order.total_cents, order.total_points),
        "Show your order reference at pickup." if ready else
        "Please wait for your ready-for-pickup email before travelling.",
        "Pickup only · " + location["office"], location["hours"] + " (Melbourne time)",
        location["arrival"], "Need help? " + location["contact"],
    ])
    return RenderedEmail(
        subject=f"{title} · {str(order.pk)[:8].upper()}",
        html=render_transactional_email(title=title, paragraphs=tuple(paragraphs),
                                        action_label="My orders", action_url=link),
        text="\n\n".join([title, *paragraphs, "My orders · " + link]),
    )


def eligible(order, kind):
    if kind == "shop_pickup_ready":
        return order.payment == "paid" and order.fulfilment == "ready" and not order.review
    return order.paid_at is not None


def past_retry_window(row, now):
    return row.first_attempt is not None and now - row.first_attempt >= timedelta(hours=23)


def retryable(order, row):
    return (row.status in ("failed", "retry") and eligible(order, row.kind)
            and not past_retry_window(row, timezone.now()))


def deliver(pk):
    now = timezone.now()
    with transaction.atomic():
        row = OrderEmail.objects.select_for_update().select_related("order").get(pk=pk)
        if row.status not in ("queued", "retry", "sending") or row.next_attempt > now:
            return
        if not eligible(row.order, row.kind):
            row.status = "suppressed"
            row.save()
            return
        if past_retry_window(row, now):
            row.status = "review"
            row.save()
            return
        if not row.payload:
            row.payload = asdict(render(row.order, row.kind))
        row.status = "sending"
        row.first_attempt = row.first_attempt or now
        row.attempts += 1
        row.next_attempt = now + timedelta(minutes=5)
        row.save()
    # No stock or payment transaction spans an external call.
    try:
        api.send(row.kind, to=row.order.email, user_id=row.order.buyer_id,
                 reply_to=row.order.pickup["contact"], idempotency_key=f"shop/{row.order_id}/{row.kind}",
                 prerendered=RenderedEmail(**row.payload))
    except SystemEmailRejected:
        row.status = "failed"
    except Exception:
        row.status = "retry" if row.attempts < 9 else "failed"
        row.next_attempt = now + timedelta(minutes=2 ** min(6, row.attempts))
    else:
        row.status = "sent"
        row.payload = {}
    row.save(update_fields=["status", "next_attempt", "payload"])
