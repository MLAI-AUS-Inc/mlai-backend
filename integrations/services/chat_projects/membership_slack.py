"""Reconcile only bot-created, explicitly reviewed private project channels."""

from __future__ import annotations

import hashlib
import os

from .binding import decoded, encoded, hex_id, private_file, require
from .pilot import write_private
from .slack_channels import ProjectSlack, lock_receipts
from .slack_review import slack_id


class MembershipSync(ProjectSlack):
    def _previous(self, channel, digest):
        path = self.directory / f"{self.key}.{hex_id(digest)}.members.json"
        receipt = decoded(private_file(path, 1024 * 1024))
        require(
            receipt.get("identity") == self.identity
            and receipt.get("channel") == channel
            and receipt.get("approval") == digest
            and isinstance(receipt.get("members"), list),
            "Review the previous channel membership receipt.",
        )
        return {slack_id(member, "UW") for member in receipt["members"]}

    def _plan(self, extra):
        self._check()
        self._verify_workspace()
        removals = extra["remove"]
        require(isinstance(removals, list))
        former = {slack_id(member, "UW") for member in removals}
        require(
            len(former) == len(removals) and not former & self.wanted,
            "Removing the bot, duplicate or current people is never permitted.",
        )
        channel = extra["channel"]
        if channel is None:
            require(not former and extra["previous_approval"] is None)
            require(
                not any(
                    (self.directory / f"{self.key}.{suffix}.json").exists()
                    for suffix in ("channel", "creating")
                ),
                "Inspect existing receipts and pin the existing channel ID.",
            )
            current = {self.approval.bot}
        else:
            require(slack_id(channel, "CG") == self._channel(), "Pin the exact approved channel ID.")
            if former:
                previous = self._previous(channel, extra["previous_approval"])
                require(former <= previous, "Remove only previously verified members.")
            else:
                require(extra["previous_approval"] is None)
            current = self._members(channel, former=former)
            require(current - self.wanted == former, "Review current membership before any removal.")
        return {
            "approval": self.approval.digest,
            "channel": channel,
            "remove": sorted(former),
            "invite": sorted(self.wanted - current),
        }

    def reconcile(self, extra, apply_digest=None):
        with lock_receipts(self.directory):
            plan = self._plan(extra)
            digest = hashlib.sha256(encoded(plan)).hexdigest()
            if apply_digest is None:
                return {
                    "preview": True,
                    "create_private": plan["channel"] is None,
                    "invite": len(plan["invite"]),
                    "remove": len(plan["remove"]),
                    "plan_sha256": digest,
                }
            require(
                os.environ.get("MLAI_PROJECT_MEMBERSHIP_APPLY") == "slack" and digest == apply_digest,
                "Slack writes need separate approval of the current preview.",
            )
            channel = self._channel(create=plan["channel"] is None)
            remaining = set(plan["remove"])
            expected = (self.wanted - set(plan["invite"])) | remaining
            for index, person in enumerate(plan["remove"]):
                self._check()
                require(self._members(channel, former=remaining) == expected)
                # Pin intent before an uncertain external write. A fresh review,
                # with a fresh digest, is required after any partial failure.
                path = self.directory / f"{self.key}.{digest}.{index}.removing.json"
                write_private(path, {"identity": self.identity, "channel": channel, "remove": person})
                self._call("conversations_kick", channel=channel, user=person)
                expected.remove(person)
                remaining.remove(person)
                require(
                    self._members(channel, former=remaining) == expected,
                    "Removal unconfirmed. Inspect channel and receipts.",
                )
            self._check()
            require(self._members(channel) == expected, "Unexpected change. Review the current roster.")
            result = self._provision(channel, approved_invites=plan["invite"])
            return {**result, "removed": len(plan["remove"]), "approval_sha256": self.approval.digest}
