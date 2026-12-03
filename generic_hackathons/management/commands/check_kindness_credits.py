"""Operator-only local validation. Never prints payloads, filenames or raw errors."""
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from generic_hackathons.credits import validate_credits


class Command(BaseCommand):
    help = "Validate protected Kindness credits configuration without displaying values."
    requires_system_checks = []
    requires_migrations_checks = False

    def add_arguments(self, parser):
        parser.add_argument("--file", help="Read a private candidate JSON file instead of runtime settings.")

    def handle(self, *args, **options):
        raw = getattr(settings, "KINDNESS_CREDITS_JSON", "")
        if options.get("file"):
            try:
                with Path(options["file"]).open(encoding="utf-8") as source:
                    raw = source.read(100_001)
            except (OSError, UnicodeError, ValueError):
                raise CommandError("content: Cannot read the candidate JSON file.") from None
        _, errors = validate_credits(raw)
        if errors:
            for error in errors:
                self.stderr.write(error)
            raise CommandError("Kindness credits validation failed; content remains unavailable.")
        self.stdout.write("Kindness credits configuration is valid (all three partners).")
