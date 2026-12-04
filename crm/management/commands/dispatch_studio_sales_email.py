from django.core.management.base import BaseCommand

from crm.studio.email import dispatch_batch


class Command(BaseCommand):
    help = "Dispatch queued one-to-one Studio sales emails."

    def handle(self, *args, **options):
        count = dispatch_batch()
        if count:
            self.stdout.write(f"Processed {count} Studio sales email(s).")
