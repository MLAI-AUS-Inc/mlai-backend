"""Pre-cutover check: can every Linear/Plane person be attributed in MLAI Chat?

Read-only. Lists each person as ready (MLAI account with a verified Chat device
key), needs sign-in (account but no device key yet), or unmatched (no MLAI
account under that email or any verified alias). Fix an unmatched person whose
work email differs by adding that address as a verified UserEmailAlias.

    python manage.py check_tracker_people --from-linear
    python manage.py check_tracker_people --email someone@example.com
"""

import time

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from community_chat.tracker_people import resolve_tracker_people

LINEAR_API = "https://api.linear.app/graphql"
LINEAR_USERS = (
    "query People($after: String) { users(first: 100, after: $after) "
    "{ nodes { id email active } pageInfo { hasNextPage endCursor } } }"
)


def active_linear_people():
    """(linear user id, email) for active human Linear users; GraphQL reads only."""
    key = getattr(settings, "LINEAR_API_KEY", "")
    if not key:
        raise CommandError("LINEAR_API_KEY is not configured.")
    people, after = [], None
    while True:
        response = requests.post(
            LINEAR_API,
            json={"query": LINEAR_USERS, "variables": {"after": after}},
            headers={"Authorization": key, "Content-Type": "application/json"},
            timeout=30,
        )
        body = response.json() if response.content else {}
        if response.status_code != 200 or body.get("errors"):
            raise CommandError(f"Linear returned HTTP {response.status_code}.")
        page = body["data"]["users"]
        people.extend(
            (node["id"], node.get("email") or "")
            for node in page["nodes"]
            # Integration and OAuth-app accounts use linear.app addresses.
            if node.get("active") and not (node.get("email") or "").lower().endswith("linear.app")
        )
        if not page["pageInfo"]["hasNextPage"]:
            return people
        after = page["pageInfo"]["endCursor"]
        time.sleep(0.2)


class Command(BaseCommand):
    help = "Read-only: check Linear/Plane people can be attributed to MLAI Chat accounts."

    def add_arguments(self, parser):
        parser.add_argument("--email", action="append", default=[], help="Email to check; repeatable.")
        parser.add_argument("--from-linear", action="store_true", help="Check every active Linear user.")

    def handle(self, *args, **options):
        sources = [("", email) for email in options["email"]]
        if options["from_linear"]:
            sources += [(f"linear:{user_id}", email) for user_id, email in active_linear_people()]
        if not sources:
            raise CommandError("Pass --email or --from-linear.")

        people = resolve_tracker_people(email for _, email in sources)
        counts = {"ready": 0, "needs sign-in": 0, "unmatched": 0}
        for (source, _), person in zip(sources, people):
            if not person.matched:
                status = "unmatched"
            elif person.device_keys:
                status = "ready"
            else:
                status = "needs sign-in"
            counts[status] += 1
            via = " (via alias)" if person.via_alias else ""
            account = f"user {person.user_id}, profile {person.profile_id}{via}" if person.matched else "-"
            self.stdout.write(f"{status:<13} {person.email:<40} {source:<45} {account}")
        self.stdout.write(
            f"\n{counts['ready']} ready, {counts['needs sign-in']} need to sign in to MLAI Chat, "
            f"{counts['unmatched']} unmatched."
        )
