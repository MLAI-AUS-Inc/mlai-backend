"""Check that Public Roo can reach the daily badge report's recipients, before go-live (02 §8.3).

Read-only apart from Slack's own calls: ``auth_test`` against
``public_roo_target()``, then ``conversations_open`` for each recipient with a
Slack ID. It posts nothing and writes nothing. It prints counts only, never
names, emails or Slack IDs.

Rollout step 5: turn on ``COMMUNITY_CHAT_BADGES_DAILY_ENABLED`` only when
``ready`` is true (Public Roo verified and at least the owner reachable).
"""

import json

from django.core.management.base import BaseCommand

from community_chat.volunteer.badges import delivery
from community_chat.volunteer.badges.recipients import digest_recipients, owner_ids


class Command(BaseCommand):
    help = "Count who Public Roo can DM the daily badge report to. Posts nothing."

    def handle(self, *args, **options):
        from integrations.services.slack_roo import public_roo_target

        recipients = digest_recipients()
        with_slack = [recipient for recipient in recipients if recipient.slack_id]
        report = {
            "identity": "not_configured",
            "recipients": len(recipients),
            "owners_configured": len(owner_ids()),
            "owners_eligible": sum(1 for recipient in recipients if recipient.is_owner),
            "no_slack_identity": len(recipients) - len(with_slack),
            "reachable": 0,
            "dm_open_failed": 0,
            "owner_reachable": False,
        }
        target = public_roo_target()
        if target is not None:
            report["identity"] = self._check_identity(target)
        if report["identity"] == "ok":
            client = self._client
            for recipient in with_slack:
                if self._can_open(client, recipient.slack_id):
                    report["reachable"] += 1
                    report["owner_reachable"] = report["owner_reachable"] or recipient.is_owner
                else:
                    report["dm_open_failed"] += 1
        report["ready"] = report["identity"] == "ok" and report["owner_reachable"]
        self.stdout.write(json.dumps(report, sort_keys=True))

    def _check_identity(self, target):
        try:
            self._client = delivery._roo_client()
            identity = self._client.auth_test()
        except Exception:  # noqa: BLE001 - reported as a count, never a traceback
            return "unavailable"
        if not identity.get("ok") or (identity.get("team_id"), identity.get("user_id")) != target:
            return "public_roo_identity_mismatch"
        return "ok"

    @staticmethod
    def _can_open(client, slack_id):
        try:
            opened = client.conversations_open(users=[slack_id])
        except Exception:  # noqa: BLE001 - a refused or failed open counts as dm_open_failed
            return False
        channel = str((opened.get("channel") or {}).get("id") or "")
        return bool(opened.get("ok")) and channel.startswith("D")
