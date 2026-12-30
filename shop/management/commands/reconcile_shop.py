"""Run every minute, including during sales pauses."""
from datetime import timedelta
import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from shop import mail, payments
from shop.models import OrderEmail, Order

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Deliver shop emails and check incomplete Stripe payments and refunds."

    def handle(self, **options):
        now = timezone.now()
        for pk in OrderEmail.objects.filter(
            next_attempt__lte=now, status__in=["queued", "retry", "sending"],
        ).order_by("next_attempt").values_list("pk", flat=True)[:100]:
            try:
                mail.deliver(pk)
            except Exception:
                logger.error("Could not process shop email %s", pk)
        for order in Order.objects.filter(
            method="stripe", payment__in=["pending", "refund_pending"], review="",
            updated_at__lt=now - timedelta(seconds=30),
        ).order_by("updated_at")[:100]:
            try:
                if order.payment == "pending":
                    payments.sync_session(order)
                else:
                    payments.sync_refund(order)
            except Exception:
                logger.error("Could not reconcile shop order %s", order.pk)
                Order.objects.filter(pk=order.pk, updated_at=order.updated_at).update(updated_at=now)
