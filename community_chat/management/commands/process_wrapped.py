import json

from django.core.management.base import BaseCommand

from community_chat import wrapped


class Command(BaseCommand):
    help = (
        "Run one MLAI Wrapped worker pass: deliver owed admin alerts, take missing stats snapshots, "
        "delete photos past their deadline and empty storage for withdrawn or deleted requests."
    )

    def add_arguments(self, parser):
        parser.add_argument("--status", action="store_true", help="Print counts only; change nothing.")

    def handle(self, *, status=False, **options):
        # Cleanup runs whether or not Wrapped is switched on, so switching off never strands media.
        self.stdout.write(json.dumps(wrapped.worker_status() if status else wrapped.tick()))
