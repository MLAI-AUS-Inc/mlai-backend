"""Run durable snapshot captures separately from web requests."""

import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from startup_updates.snapshot_queue import run_once


class Command(BaseCommand):
    help = "Capture and pin queued Pulse snapshots."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once", action="store_true", help="Try one eligible snapshot and exit."
        )

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            worked = run_once()
            if options["once"]:
                return
            if not worked:
                time.sleep(2)
