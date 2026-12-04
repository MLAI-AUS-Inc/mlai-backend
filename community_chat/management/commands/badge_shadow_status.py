"""Report aggregate retained shadow coverage for badge release review."""

import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from community_chat.volunteer.badges import backfill


class Command(BaseCommand):
    help = "Show completed shadow dates, required dates and shortfall per current rule version."

    def add_arguments(self, parser):
        parser.add_argument("--rules", default="all", help="all or comma-separated rule IDs")

    def handle(self, *args, **options):
        try:
            rules = backfill.resolve_rules(options["rules"])
        except backfill.PlanError as exc:
            raise CommandError(str(exc)) from exc
        with backfill.read_only():
            rows = backfill.shadow_status(rules, now=timezone.now())
        self.stdout.write(json.dumps({"rules": rows}, sort_keys=True))
