"""Run one grants scan by hand and print the message. Posts only with --post."""
from __future__ import annotations

import json
import time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from startup_grants.models import GrantScanRun
from startup_grants.services import _local_now, advance_run, start_run


class Command(BaseCommand):
    help = "Research grants for chosen startups (or today's picks), cross-match, and print the post."

    def add_arguments(self, parser):
        parser.add_argument("--company", action="append", default=[], help="Startup (company) UUID; repeat for two.")
        parser.add_argument("--post", action="store_true", help="Post to Slack. Without it nothing is posted.")
        parser.add_argument("--poll-seconds", type=int, default=30)
        parser.add_argument("--max-minutes", type=int, default=60)

    def handle(self, *args, **options):
        run = start_run(
            today=_local_now().date(), trigger_source="manual",
            company_ids=options["company"] or None, post_to_slack=bool(options["post"]),
        )
        if options["company"] and len(run.picked) != len(set(options["company"])):
            self.stderr.write("Some --company ids are not eligible (closed, excluded or no description).")
        deadline = time.monotonic() + options["max_minutes"] * 60
        while run.status in GrantScanRun.OPEN_STATUSES:
            if time.monotonic() > deadline:
                raise CommandError(f"Run {run.pk} still {run.status}; the scheduler will finish it if enabled.")
            time.sleep(max(5, options["poll_seconds"]))
            run = advance_run(run)
        self.stdout.write(json.dumps({"run_id": run.pk, "status": run.status, "error": run.error_message,
                                      "picked": [p["name"] for p in run.picked]}))
        if run.message_text:
            self.stdout.write("\n" + run.message_text)
