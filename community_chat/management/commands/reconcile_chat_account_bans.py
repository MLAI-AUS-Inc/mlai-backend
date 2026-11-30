"""Retry persisted account-ban revocations without starting Slack workers."""

import json

from django.core.management.base import BaseCommand, CommandError

from community_chat.account_bans import process_account_ban_revocations


class Command(BaseCommand):
    help = "Retry a bounded batch of pending Chat account-ban revocations."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=20)

    def handle(self, *args, **options):
        if not 1 <= options["limit"] <= 100:
            raise CommandError("--limit must be between 1 and 100")
        result = process_account_ban_revocations(limit=options["limit"])
        self.stdout.write(json.dumps({"status": "completed", **result}, sort_keys=True))
