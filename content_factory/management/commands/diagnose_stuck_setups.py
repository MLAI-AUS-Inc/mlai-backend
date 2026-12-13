"""Read-only setup doctor report: who is not Ready, and why."""
import json

from django.core.management.base import BaseCommand
from django.db import transaction

from content_factory import website_setup_doctor as doctor


class Command(BaseCommand):
    help = "Read-only: one cause and next move for every connected startup that is not Ready. Changes nothing."

    def add_arguments(self, parser):
        parser.add_argument("--organization-id", type=int)
        parser.add_argument("--limit", type=int, default=500)
        parser.add_argument("--live", action="store_true", help="Also fetch each merged setup's public articles page once.")

    def handle(self, *args, **options):
        with transaction.atomic():
            report = doctor.report(limit=max(1, min(2000, options["limit"])), organization_id=options.get("organization_id"),
                                   probe=doctor.live_marker_probe if options["live"] else None)
            transaction.set_rollback(True)
        self.stdout.write(json.dumps(report, sort_keys=True, default=str))
