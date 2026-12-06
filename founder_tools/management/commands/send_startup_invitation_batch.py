"""Process one bounded batch from the startup invitation and Pulse share outboxes."""
from django.core.management.base import BaseCommand

from founder_tools import update_viewers
from founder_tools.startup_invite_delivery import process_due


class Command(BaseCommand):
    help = "Send a batch of committed startup invitations and Pulse share emails through transactional Resend."

    def handle(self, **options):
        count = process_due()
        if count:
            self.stdout.write(f"Processed {count} startup invitation deliveries.")
        shared = update_viewers.process_due()
        if shared:
            self.stdout.write(f"Processed {shared} Pulse share deliveries.")
