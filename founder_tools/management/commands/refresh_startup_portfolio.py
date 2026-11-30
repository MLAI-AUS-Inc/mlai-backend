"""Report or populate the 12-week portfolio history."""

import json

from django.core.management.base import BaseCommand

from founder_tools.portfolio_snapshots import refresh


class Command(BaseCommand):
    help = "Preview startup engagement snapshots. Use --apply to persist them."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        self.stdout.write(json.dumps(refresh(dry_run=not options["apply"])))
