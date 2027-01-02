"""Have Roo DM members that their MLAI Wrapped is ready (``community_chat.wrapped_roo_notify``).

A dry run by default: it lists who would be messaged and why others are
skipped, and sends nothing. ``--send`` messages them, at most once per member
per year, so a rerun only reaches members who were not messaged yet.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from community_chat import wrapped_roo_notify as notify


class Command(BaseCommand):
    help = "Roo's 'your MLAI Wrapped is ready' DM. Dry run unless --send."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", help="List who would be messaged (the default).")
        mode.add_argument("--send", action="store_true", help="Send the messages.")
        parser.add_argument(
            "--email", action="append", default=[], metavar="EMAIL",
            help="Only this member's account email; repeat for several.",
        )
        parser.add_argument("--year", type=int, help="Wrapped year (default COMMUNITY_CHAT_WRAPPED_YEAR).")
        parser.add_argument(
            "--limit", type=int, default=notify.DEFAULT_LIMIT,
            help=f"Most messages to send in this run (1-{notify.MAX_LIMIT}); rerun for the rest.",
        )

    def handle(self, *args, **options):
        if not 1 <= options["limit"] <= notify.MAX_LIMIT:
            raise CommandError(f"--limit must be between 1 and {notify.MAX_LIMIT}.")
        try:
            result = notify.run(
                year=options["year"], emails=options["email"], send=options["send"], limit=options["limit"],
            )
        except notify.NotifyError as error:
            raise CommandError(f"{error.code}: {error.detail}") from None
        self.stdout.write(json.dumps(result, indent=2, ensure_ascii=False))
