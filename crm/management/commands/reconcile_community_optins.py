"""Reconcile community contacts and marketing permission independently of campaigns."""

import json

from django.core.management.base import BaseCommand

from crm.community_optins import sync_community_optins


class Command(BaseCommand):
    help = "Reconcile onboarded contacts, explicit marketing opt-ins and withdrawals; never send email."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        counts = sync_community_optins(dry_run=options["dry_run"])
        self.stdout.write(json.dumps({"status": "completed", "dry_run": options["dry_run"],
                                      "counts": counts}, sort_keys=True))
