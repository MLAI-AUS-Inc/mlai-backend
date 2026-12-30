"""Repeatable reconciliation of the Play voided purchases feed."""
from django.core.management.base import BaseCommand, CommandError

from roo.play_purchases import reverse
from roo.play_verification import InvalidPurchase, Unavailable, voided_tokens


class Command(BaseCommand):
    help = "Reconcile the past 30 days of refunded and charged-back Play purchases"

    def handle(self, *args, **options):
        try:
            count = sum(reverse(key) for key in voided_tokens())
        except (InvalidPurchase, Unavailable):
            raise CommandError("Play reconciliation incomplete. Retry the full window.") from None
        self.stdout.write(f"Reversed {count} Google Play purchases.")
