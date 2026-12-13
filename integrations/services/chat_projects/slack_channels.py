"""Private Slack provisioning and lead DMs. Never adopt a channel by name or write to a shared room."""

from __future__ import annotations

import fcntl
import os
import re
from contextlib import contextmanager
from pathlib import Path

from slack_sdk.errors import SlackApiError

from .binding import ReviewRequired, decoded, hex_id, private_file, require
from .pilot import write_private
from .slack_review import Approval, ProjectReader, slack_id


@contextmanager
def lock_receipts(directory):
    """Serialize applies in the single operator-owned receipt directory."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        require(
            info.st_uid == os.getuid() and not info.st_mode & 0o077, "Use one private 0700 receipt directory."
        )
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def check_link(approval, pubkey, *, resolve, account):
    """A current account-backed link is required even when the manifest was approved."""
    lookup = {"slack_workspace_id": approval.workspace, "buzz_pubkey": pubkey}
    link, owner = resolve(**lookup), account(**lookup)
    require(
        link
        and owner
        and link.get("identity_source") == "mlai_account"
        and link.get("user_profile_id")
        and link["user_profile_id"] == owner.get("user_profile_id")
        and link.get("buzz_pubkey") == owner.get("public_key") == pubkey
        and link.get("slack_workspace_id") == approval.workspace
        and link.get("slack_user_id") == approval.members[pubkey]
        and owner.get("slack_user_id") in ("", approval.members[pubkey]),
        "Review revoked, missing or conflicting Slack identity links.",
    )


class ProjectSlack:
    """One reviewed project. Slack client is passed explicitly, never inherited from an OAuth reader."""

    def __init__(self, reader: ProjectReader, approval: Approval, client, directory, *, resolve, account):
        self.reader, self.approval, self.client = reader, approval, client
        self.resolve, self.account = resolve, account
        grant = reader.binding
        self.identity = {
            "community": grant.community_id,
            "team": grant.channel_id,
            "project": approval.project,
            "workspace": approval.workspace,
            "bot": approval.bot,
            "name": approval.name,
        }
        self.directory = Path(directory)
        self.key = f"{grant.community_id}-{grant.channel_id}-{approval.project}"
        self.wanted = set(approval.members.values()) | {approval.bot}

    def _call(self, method, **kwargs):
        try:
            result = getattr(self.client, method)(**kwargs)
        except SlackApiError as error:
            if error.response.status_code == 429:
                raise ReviewRequired(
                    "Slack rate limit. Wait, then reconcile receipts before retry."
                ) from None
            raise ReviewRequired("Slack rejected the operation. Inspect receipts and workspace.") from None
        except Exception:  # noqa: BLE001 -- SDK transport failures can echo private messages
            # Never include Slack's response, token, message body or request URL in the error.
            raise ReviewRequired("Unconfirmed Slack operation. Inspect receipts before retry.") from None
        require(result.get("ok") is True, "Slack operation failed. Review receipts.")
        return result

    def _check(self):
        for key in self.approval.members:
            check_link(self.approval, key, resolve=self.resolve, account=self.account)
        self.reader.check(self.approval)

    def _identity(self):
        auth = self._call("auth_test")
        require(
            auth.get("team_id") == self.approval.workspace
            and auth.get("user_id") == self.approval.bot
            and auth.get("bot_id"),
            "Wrong Slack bot or workspace.",
        )

    def _verify_workspace(self):
        self._identity()
        for member in sorted(self.approval.members.values()):
            self._human(member)

    def _human(self, user_id):
        user = self._call("users_info", user=user_id).get("user")
        require(
            isinstance(user, dict)
            and user.get("id") == user_id
            and user.get("team_id") == self.approval.workspace
            and user.get("deleted") is False
            and user.get("is_bot") is False
            and not any(
                user.get(flag)
                for flag in (
                    "is_app_user",
                    "is_stranger",
                    "is_external",
                    "is_invited_user",
                    "is_restricted",
                    "is_ultra_restricted",
                )
            )
            and user_id != "USLACKBOT",
            "Missing, inactive, guest, external or non-human Slack account. Review before granting access.",
        )

    def _members(self, channel, *, former=frozenset()):
        info = self._call("conversations_info", channel=channel)["channel"]
        require(
            info.get("id") == channel
            and info.get("name") == self.approval.name
            and info.get("creator") == self.approval.bot
            and info.get("is_member") is True
            and info.get("is_private") is True
            and info.get("is_archived") is False
            and info.get("is_shared") is False
            and info.get("is_ext_shared") is False
            and info.get("is_org_shared") is False
            and not any(
                info.get(flag)
                for flag in (
                    "is_pending_ext_shared",
                    "is_im",
                    "is_mpim",
                    "pending_shared",
                    "pending_connected_team_ids",
                )
            )
            and info.get("context_team_id", self.approval.workspace) == self.approval.workspace
            and set(info.get("shared_team_ids", [])) <= {self.approval.workspace},
            "Channel identity, privacy or workspace differs from approval.",
        )
        current, cursors, cursor = set(), set(), ""
        for _ in range(200):
            result = self._call("conversations_members", channel=channel, cursor=cursor, limit=200)
            members = result["members"]
            require(isinstance(members, list))
            for member in members:
                require(
                    slack_id(member, "UW") in self.wanted | former and member not in current,
                    "Unexpected Slack member. Review before changing the channel.",
                )
                current.add(member)
            cursor = result["response_metadata"]["next_cursor"]
            require(isinstance(cursor, str) and cursor not in cursors)
            if not cursor:
                require(self.approval.bot in current, "Bot is not a member.")
                return current
            cursors.add(cursor)
        raise ReviewRequired("Incomplete Slack roster.")

    def _channel(self, *, create=False):
        receipt = self.directory / f"{self.key}.channel.json"
        if receipt.exists():
            saved = decoded(private_file(receipt))
            require(saved["identity"] == self.identity, "Project channel binding changed. Review required.")
            return slack_id(saved["channel"], "CG")
        require(create, "Provision the project privately before sending any report request.")
        pending = self.directory / f"{self.key}.creating.json"
        require(not pending.exists(), "Unconfirmed creation. Reconcile the Slack channel before retry.")
        self.reader.check(self.approval)
        write_private(pending, {"identity": self.identity, "approval": self.approval.digest})
        created = self._call("conversations_create", name=self.approval.name, is_private=True)["channel"]
        require(created.get("is_private") is True and created.get("name") == self.approval.name)
        channel = slack_id(created["id"], "CG")
        write_private(
            receipt, {"identity": self.identity, "channel": channel, "approval": self.approval.digest}
        )
        return channel

    def provision(self):
        with lock_receipts(self.directory):
            self._check()
            self._verify_workspace()
            return self._provision(self._channel(create=True))

    def _provision(self, channel, *, approved_invites=None):
        """Invite missing members while holding the receipt lock."""
        current = self._members(channel)
        if approved_invites is not None:
            require(self.wanted - current == set(approved_invites), "Roster changed since preview.")
        added = 0
        while current != self.wanted:
            batch = sorted(self.wanted - current)[:100]
            self._check()
            if approved_invites is not None:
                for member in batch:
                    self._human(member)
            self._call("conversations_invite", channel=channel, users=batch)
            updated = self._members(channel)
            require(updated == current | set(batch), "Partial Slack invitation. Reconcile before retry.")
            added += len(batch)
            current = updated
        self._check()
        receipt = self.directory / f"{self.key}.{self.approval.digest}.members.json"
        result = {
            "identity": self.identity,
            "channel": channel,
            "members": sorted(current),
            "approval": self.approval.digest,
            "MANAGED_CHANNEL_SLACK_SECTIONS": {self.approval.workspace: {channel: "project"}},
        }
        if receipt.exists():
            require(decoded(private_file(receipt, 1024 * 1024)) == result)
        else:
            write_private(receipt, result)
        return {"verified_people": len(current) - 1, "added": added}

    def notify(self, event_id):
        """A report is a request, never financial data. Only the exact approved lead receives this DM."""
        with lock_receipts(self.directory):
            pending = self.directory / f"report-{hex_id(event_id)}.pending.json"
            done = self.directory / f"report-{event_id}.sent.json"
            self._check()
            message = self.reader.report(self.approval, event_id)
            lead = self.approval.members[self.approval.lead]
            if done.exists():
                saved = decoded(private_file(done))
                require(
                    saved["identity"] == self.identity
                    and saved["lead"] == lead
                    and saved["event"] == event_id
                )
                return {"sent": 0, "already_sent": 1}
            require(not pending.exists(), "Unconfirmed Slack DM. Check receipts before retry.")
            self._verify_workspace()
            channel = self._channel()
            require(
                self._members(channel) == self.wanted, "Reconcile project membership before sending a DM."
            )
            self.reader.check(self.approval)
            dm = self._call("conversations_open", users=[lead], return_im=True)["channel"]
            require(dm.get("user") == lead and dm.get("is_im") is True and not dm.get("is_mpim"))
            target = slack_id(dm["id"], "D")
            self._check()
            require(self.reader.report(self.approval, event_id) == message)
            receipt = {
                "identity": self.identity,
                "lead": lead,
                "event": event_id,
                "approval": self.approval.digest,
                "dm": target,
            }
            write_private(pending, receipt)
            result = self._call(
                "chat_postMessage",
                channel=target,
                text="New project report request",
                blocks=[{"type": "section", "text": {"type": "plain_text", "text": message}}],
                mrkdwn=False,
                unfurl_links=False,
                unfurl_media=False,
                parse="none",
            )
            require(
                result.get("channel") == target
                and isinstance(result.get("ts"), str)
                and re.fullmatch(r"[0-9]+\.[0-9]+", result["ts"])
            )
            write_private(done, {**receipt, "ts": result["ts"]})
            return {"sent": 1, "already_sent": 0}
