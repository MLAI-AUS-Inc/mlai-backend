"""Preview or record a signed, case-bound external deletion receipt."""
from pathlib import Path
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from community_chat.deletion_receipts import CHECKS, ReceiptError, verify_case
from community_chat.models import AccountDeletionRequest, AccountDeletionTask


class Command(BaseCommand):
    help = "Verify a signed external deletion receipt. No changes unless --apply is given."

    def add_arguments(self, parser):
        parser.add_argument("request_id", type=UUID)
        parser.add_argument("target", choices=tuple(CHECKS))
        parser.add_argument("receipt", type=Path)
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        try:
            with options["receipt"].open("rb") as stream:
                raw = stream.read(8193)
            digest = verify_case(options["request_id"], options["target"], raw, apply=options["apply"])
        except (OSError, AccountDeletionRequest.DoesNotExist, AccountDeletionTask.DoesNotExist):
            raise CommandError("Case, task or receipt unavailable.") from None
        except ReceiptError as exc:
            raise CommandError(str(exc)) from None
        action = "Recorded" if options["apply"] else "Preview only"
        self.stdout.write(f"{action} — verified receipt SHA-256 {digest}")
