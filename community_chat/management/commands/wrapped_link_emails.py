"""Link MLAI Chat accounts, by email, to their tagged person in media-intel so they get that person's Wrapped.

Reads a JSON object ``{"email": "person_id", ...}`` on stdin. For each entry it finds the one active account with
that email (its primary email, or a verified alias, case ignored), checks the person is named in media-intel's
People, and links the member's request for the year to them (``wrapped.operator_link``): created or relinked on
the people route and started, so the member sees the video when they open Wrapped, with no photo and no consent
prompt. Running it again changes nothing.

It prints one line of JSON per entry with the email, the person id and the result: ``linked``,
``already_linked``, ``no_account``, ``ambiguous`` (several accounts), ``unknown_person``, ``withdrawn`` (the
member deleted this year's Wrapped: left alone) or ``kept_manual_request`` (an operator's manual request: left
alone). No other personal data is printed.
"""

import json
import sys

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from community_chat import media_intel_shows as mi
from community_chat import wrapped, wrapped_people as people
from core.models import UserEmailAlias


def accounts(email):
    users = get_user_model().objects
    email = users.normalize_email(email)
    aliased = UserEmailAlias.objects.filter(email__iexact=email, verified_at__isnull=False).values("user_id")
    return list(users.filter(Q(email__iexact=email) | Q(pk__in=aliased), is_active=True).distinct()[:2])


class Command(BaseCommand):
    help = "Link MLAI Chat accounts by email to tagged people in media-intel (JSON {email: person_id} on stdin)."
    stealth_options = ("stdin",)

    def handle(self, **options):
        try:
            entries = json.loads((options.get("stdin") or sys.stdin).read())
        except ValueError:
            raise CommandError("stdin must be a JSON object of email to person id.") from None
        if not isinstance(entries, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in entries.items()):
            raise CommandError("stdin must be a JSON object of email to person id.")
        try:
            named = people.directory()["labels"]
        except mi.ShowError as error:
            raise CommandError(f"media-intel: {error.code}") from None
        totals = {}
        for email, person in entries.items():
            result = self._link(email, person.strip(), named)
            totals[result] = totals.get(result, 0) + 1
            self.stdout.write(json.dumps({"email": email, "person_id": person, "result": result}))
        self.stdout.write(json.dumps({"totals": totals}))

    def _link(self, email, person, named):
        if person not in named:
            return "unknown_person"
        found = accounts(email)
        if not found:
            return "no_account"
        if len(found) > 1:
            return "ambiguous"
        return wrapped.operator_link(found[0], person)
