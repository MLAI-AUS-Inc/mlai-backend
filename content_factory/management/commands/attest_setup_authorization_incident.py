"""Deployment-operator import. There is deliberately no HTTP endpoint for creating incident receipts."""

import json
import sys

from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError

from content_factory.setup_authorization_incident import LOG_LIMIT, record


class Command(BaseCommand):
    help = "Validate a paired, timestamped backend web error and access-log excerpt on stdin."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Persist the scoped receipt after validation."
        )

    def handle(self, *args, **options):
        try:
            receipt = record(sys.stdin.buffer.read(LOG_LIMIT + 1), apply=options["apply"])
        except (ValueError, UnicodeError, ObjectDoesNotExist) as exc:
            raise CommandError("The authorization incident could not be verified.") from exc
        self.stdout.write(json.dumps(receipt))
