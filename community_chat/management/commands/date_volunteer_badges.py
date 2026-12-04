"""Date undated badge grants from a reviewed dating file (02 §5.2). Metadata only.

    date_volunteer_badges --plan dating-<UTC>.json                       # preview (default)
    date_volunteer_badges --plan dating-<UTC>.json --apply --sha256 <hex> --reviewer-id <id>

For each row it locks the grant and checks that it is awarded, has no
``awarded_on`` yet, and that the date is no later than the grant's
``occurred_at`` day. It then sets only ``awarded_on``, ``awarded_on_source``,
``dated_by`` and ``dated_with_sha256``. Prints counts only.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from community_chat.volunteer.badges import backfill


class Command(BaseCommand):
    help = "Preview (default) or apply a reviewed badge dating file."

    def add_arguments(self, parser):
        parser.add_argument("--plan", type=Path, required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--sha256")
        parser.add_argument("--reviewer-id", type=int)

    def handle(self, *args, **options):
        try:
            data = options["plan"].read_bytes()
        except OSError:
            raise CommandError("Dating file unreadable") from None
        try:
            if options["apply"]:
                if not options["sha256"] or options["reviewer_id"] is None:
                    raise CommandError("--apply needs --sha256 and --reviewer-id")
                result = dict(backfill.apply_dating(data, sha256=options["sha256"],
                                                    reviewer_id=options["reviewer_id"]), applied=True)
            else:
                sha = backfill.sha256_hex(data)
                plan = backfill.load_dating(data, sha256=sha)
                with backfill.read_only():
                    result = dict(backfill.preview_dating(plan), applied=False, sha256=sha)
        except backfill.PlanError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(result, sort_keys=True))
