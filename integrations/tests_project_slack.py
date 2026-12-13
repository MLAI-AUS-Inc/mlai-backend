"""Synthetic, signed Projects states and in-memory Slack. Never connects to any service."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from coincurve import PrivateKey

from integrations.services.chat_projects import slack
from integrations.services.chat_projects.binding import Binding, ReviewRequired, encoded
from integrations.services.chat_projects.relay import sign
from integrations.services.chat_projects.slack_channels import ProjectSlack
from integrations.services.chat_projects.slack_review import Approval, ProjectReader

TEAM = "T01234567"
BOT = "U01234567"
LEAD = "U12345678"
CLIENT = "U23456789"
BUILDER = "U34567890"
ROOM = "C01234567"
DM = "D01234567"


def pub(key):
    return key.public_key_xonly.format().hex()


class FakeSlack:
    def __init__(self):
        self.auth = {"ok": True, "bot_id": "B12345678", "user_id": BOT, "team_id": TEAM}
        self.info = {
            "id": ROOM,
            "is_private": True,
            "is_member": True,
            "is_shared": False,
            "is_org_shared": False,
            "creator": BOT,
            "is_archived": False,
            "is_ext_shared": False,
            "name": "project-example",
        }
        self.people = {
            key: {"id": key, "team_id": TEAM, "is_bot": False, "deleted": False}
            for key in [LEAD, CLIENT, BUILDER]
        }
        self.members = [BOT]
        self.calls = []
        self.messages = []
        self.dm = {"id": DM, "user": LEAD, "is_im": True}

    def auth_test(self):
        return self.auth

    def users_info(self, *, user):
        return {"ok": True, "user": self.people[user]}

    def conversations_info(self, *, channel):
        assert channel == ROOM
        return {"ok": True, "channel": self.info}

    def conversations_create(self, *, name, is_private):
        assert is_private is True and name == "project-example"
        self.calls.append("create")
        return {"ok": True, "channel": self.info}

    def conversations_members(self, *, channel, cursor, limit):
        assert channel == ROOM
        start = int(cursor or "0")
        next_cursor = str(start + 2) if len(self.members) > start + 2 else ""
        return {
            "ok": True,
            "members": self.members[start : start + 2],
            "response_metadata": {"next_cursor": next_cursor},
        }

    def conversations_invite(self, *, channel, users):
        assert channel == ROOM and not set(users) & set(self.members)
        self.calls.append("invite")
        self.members.extend(users)
        return {"ok": True}

    def conversations_open(self, *, users, return_im):
        assert users == [LEAD] and return_im
        self.calls.append("open")
        return {"ok": True, "channel": self.dm}

    def chat_postMessage(self, **kwargs):
        self.messages.append(kwargs)
        return {"ok": True, "channel": kwargs["channel"], "ts": "1234.56789"}


class ProjectSlackTest(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, MLAI_CHAT_PROJECTS_PILOT="1")
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.client, self.lead, self.builder, self.device, self.relay = [PrivateKey() for _ in range(5)]
        self.scope = {
            "community_id": str(uuid4()),
            "channel_id": str(uuid4()),
            "organization": "example",
            "actor": "operator",
            "device": pub(self.device),
            "relay": pub(self.relay),
            "expires_at": int(time.time()) + 720,
        }
        self.binding = Binding(**self.scope, refs_sha256="0" * 64, scopes=("read", "rooms"))
        self.acl = {"lead": pub(self.lead), "clients": [pub(self.client)], "builders": [pub(self.builder)]}
        self.data = dict(
            **self.scope,
            **self.acl,
            project=str(uuid4()),
            version=2,
            workspace=TEAM,
            bot=BOT,
            name="project-example",
            allow_reports=True,
            members={pub(self.lead): LEAD, pub(self.client): CLIENT, pub(self.builder): BUILDER},
        )
        evidence = b"Explicit synthetic project contact authorization"
        digest = hashlib.sha256(evidence).hexdigest()
        self.evidence = self.root / f"client-{digest}.evidence"
        self.evidence.write_bytes(evidence)
        self.evidence.chmod(0o600)
        self.data["client_confirmations"] = {pub(self.client): digest}
        self.approval = Approval.read(self.binding, encoded(self.data), self.root)
        self.state = self.project()
        self.request = self.report()
        self.reader = ProjectReader(self.binding, self.device)
        fake_post = patch.object(ProjectReader, "_post", side_effect=self.query)
        fake_post.start()
        self.addCleanup(fake_post.stop)
        self.fake = FakeSlack()
        self.service = ProjectSlack(
            self.reader, self.approval, self.fake, self.root, resolve=self.resolve, account=self.account
        )

    def resolve(self, **kwargs):
        key = kwargs["buzz_pubkey"]
        return dict(
            **kwargs,
            identity_source="mlai_account",
            user_profile_id=key,
            slack_user_id=self.approval.members[key],
        )

    def account(self, *, buzz_pubkey, slack_workspace_id):
        return {
            "user_profile_id": buzz_pubkey,
            "public_key": buzz_pubkey,
            "slack_user_id": self.approval.members[buzz_pubkey],
        }

    def test_legacy_or_conflicting_directory_links_block_before_creation(self):
        for fields in [
            {"identity_source": "legacy_key"},
            {"slack_user_id": "U87654321"},
            {"user_profile_id": "changed"},
            {"slack_workspace_id": "T87654321"},
        ]:
            with patch.object(
                self.service,
                "resolve",
                side_effect=lambda fields=fields, **kw: {**self.resolve(**kw), **fields},
            ):
                self.assertRaises(ReviewRequired, self.service.provision)
        with patch.object(self.service, "account", return_value=None):
            self.assertRaises(ReviewRequired, self.service.provision)
        self.assertFalse(self.fake.calls)

    def test_recheck_after_room_created_prevents_stale_invite(self):
        def revoke(**kwargs):
            if "create" in self.fake.calls:
                return None
            return self.resolve(**kwargs)

        with patch.object(self.service, "resolve", side_effect=revoke):
            self.assertRaises(ReviewRequired, self.service.provision)
        self.assertEqual(self.fake.calls, ["create"])

    def project(self, **fields):
        row = {"id": self.approval.project, "version": 2, "archived_at": None, "access": self.acl}
        row.update(fields)
        return sign(
            self.relay,
            39101,
            [["h", self.binding.channel_id], ["d", row["id"]], ["v", str(row["version"])]],
            encoded(row).decode(),
        )

    def report(self, *, author=None, lead=None, project=None, **fields):
        tags = [
            ["h", self.binding.channel_id],
            ["project", project or self.approval.project],
            ["p", lead or pub(self.lead)],
        ]
        return sign(author or self.client, 44010, tags, encoded({"type": "hours", **fields}).decode())

    def query(self, path, body):
        assert path == "/query" and body[0]["#h"] == [self.binding.channel_id]
        if body[0]["kinds"] == [39101]:
            assert body[0]["#d"] == [self.approval.project] and body[0]["authors"] == [pub(self.relay)]
            return [self.state]
        assert body[0]["kinds"] == [44010] and body[0]["ids"] == [self.request["id"]]
        return [self.request]

    def test_private_provision_idempotent_verified_pages_and_section(self):
        self.assertEqual(self.service.provision(), {"verified_people": 3, "added": 3})
        self.assertEqual(self.service.provision()["added"], 0)
        self.assertEqual(self.fake.calls, ["create", "invite"])
        self.assertEqual(set(self.fake.members), {LEAD, BOT, CLIENT, BUILDER})
        saved = next(self.root.glob("*.members.json"))
        self.assertEqual(
            json.loads(saved.read_bytes())["MANAGED_CHANNEL_SLACK_SECTIONS"], {TEAM: {ROOM: "project"}}
        )
        self.assertFalse(saved.stat().st_mode & 0o077)
        self.fake.members.remove(BUILDER)
        self.assertEqual(self.service.provision()["added"], 1)

    def test_review_complete_unique_scoped(self):
        for fields in [
            {"actor": "other"},
            {"organization": "other"},
            {"community_id": str(uuid4())},
            {"channel_id": str(uuid4())},
            {"members": {}},
            {"name": "bad name"},
            {"members": {**self.data["members"], pub(self.client): LEAD}},
            {"members": {**self.data["members"], pub(self.builder): BOT}},
            {"builders": [pub(self.client)]},
        ]:
            self.assertRaises(
                ReviewRequired, Approval.read, self.binding, encoded({**self.data, **fields}), self.root
            )

    def test_hold_without_confirmed_clients(self):
        for fields in [
            {
                "clients": [],
                "members": {pub(self.lead): LEAD, pub(self.builder): BUILDER},
                "client_confirmations": {},
            },
            {"client_confirmations": {}},
            {"client_confirmations": {pub(self.client): "placeholder"}},
        ]:
            self.assertRaises(
                ReviewRequired, Approval.read, self.binding, encoded({**self.data, **fields}), self.root
            )
        self.evidence.write_bytes(b"changed")
        self.assertRaises(ReviewRequired, Approval.read, self.binding, encoded(self.data), self.root)
        self.evidence.unlink()
        self.assertRaises(ReviewRequired, Approval.read, self.binding, encoded(self.data), self.root)

    def test_unsigned_missing_revoked_stale_roles(self):
        for state in [
            {**self.state, "sig": "0" * 128},
            self.project(archived_at=42),
            self.project(version=3),
            self.project(access=None),
            self.project(access={**self.acl, "clients": []}),
            self.project(access={**self.acl, "lead": pub(self.client)}),
        ]:
            self.state = state
            self.assertRaises(ReviewRequired, self.service.provision)
        self.assertFalse(self.fake.calls)

    def test_wrong_workspace_and_disallowed_accounts_fail_before_creation(self):
        for field in [
            "deleted",
            "is_restricted",
            "is_ultra_restricted",
            "is_stranger",
            "is_bot",
            "is_app_user",
        ]:
            with patch.dict(self.fake.people[CLIENT], {field: True}):
                self.assertRaises(ReviewRequired, self.service.provision)
        self.fake.auth["team_id"] = "T87654321"
        self.assertRaises(ReviewRequired, self.service.provision)
        self.assertFalse(self.fake.calls)

    def test_no_adoption_or_widening(self):
        self.service.provision()
        for field in [
            {"is_private": False},
            {"is_archived": True},
            {"is_ext_shared": True},
            {"is_org_shared": True},
            {"is_member": False},
            {"is_pending_ext_shared": True},
            {"name": "renamed"},
            {"creator": BUILDER},
            {"shared_team_ids": ["T87654321"]},
        ]:
            with patch.dict(self.fake.info, field):
                self.assertRaises(ReviewRequired, self.service.provision)
        self.fake.members.append("U87654321")
        self.assertRaises(ReviewRequired, self.service.provision)
        self.assertRaises(ReviewRequired, self.service.notify, self.request["id"])
        self.assertEqual(self.fake.calls, ["create", "invite"])

    def test_uncertain_creation_never_retries_or_adopts(self):
        with patch.object(
            self.fake, "conversations_create", side_effect=TimeoutError("private data")
        ) as create:
            for _ in range(2):
                self.assertRaises(ReviewRequired, self.service.provision)
            self.assertEqual(create.call_count, 1)

    def test_partial_invitation_only_retries_missing(self):
        def partial(**kwargs):
            self.fake.members.append(CLIENT)
            return {"ok": True}

        with patch.object(self.fake, "conversations_invite", side_effect=partial):
            self.assertRaises(ReviewRequired, self.service.provision)
        self.assertEqual(self.service.provision()["added"], 2)

    def test_report_private_plain_text_exactly_once(self):
        self.service.provision()
        self.request = self.report(
            type="breakdown",
            start_date="2026-04-01",
            end_date="2026-04-30",
            note="<!channel> <https://example.com>",
        )
        self.assertEqual(self.service.notify(self.request["id"])["sent"], 1)
        self.assertEqual(self.service.notify(self.request["id"])["already_sent"], 1)
        (message,) = self.fake.messages
        self.assertEqual(message["channel"], DM)
        self.assertFalse(message["mrkdwn"] or message["unfurl_links"])
        text = message["blocks"][0]["text"]
        self.assertEqual(text["type"], "plain_text")
        self.assertIn("2026-04-30", text["text"])
        self.assertIn("breakdown", text["text"])
        self.assertNotIn("<!channel>", message["text"])
        for receipt in self.root.iterdir():
            self.assertNotIn("<!channel>", receipt.read_text())

    def test_reports_require_current_explicit_consent_and_bound_roles(self):
        self.service.provision()
        for request in [
            self.report(author=self.builder),
            self.report(lead=pub(self.builder)),
            self.report(project=str(uuid4())),
            self.report(note="é" * 1025),
            self.report(type="unknown"),
            self.report(start_date="2026-01-01"),
            self.report(start_date="2026-05-01", end_date="2026-04-01"),
            {**self.request, "sig": "a" * 128},
        ]:
            self.request = request
            self.assertRaises(ReviewRequired, self.service.notify, self.request["id"])
        self.request = self.report()
        approval = Approval.read(self.binding, encoded({**self.data, "allow_reports": False}), self.root)
        self.assertRaises(ReviewRequired, self.reader.report, approval, self.request["id"])
        self.fake.dm["user"] = CLIENT
        self.assertRaises(ReviewRequired, self.service.notify, self.request["id"])
        self.assertFalse(self.fake.messages)

    def test_disabled_client_holds_report_before_opening_dm(self):
        self.service.provision()
        self.fake.people[CLIENT]["deleted"] = True
        self.assertRaises(ReviewRequired, self.service.notify, self.request["id"])
        self.assertEqual(self.fake.calls, ["create", "invite"])

    def test_cannot_send_unprovisioned_report(self):
        self.assertRaises(ReviewRequired, self.service.notify, self.request["id"])
        self.assertEqual(self.fake.calls, [])

    def test_repeated_member_cursor_never_invites(self):
        page = {"ok": True, "members": [], "response_metadata": {"next_cursor": "repeat"}}
        with patch.object(self.fake, "conversations_members", return_value=page):
            self.assertRaises(ReviewRequired, self.service.provision)
        self.assertEqual(self.fake.calls, ["create"])

    def test_uncertain_dm_will_not_double_send(self):
        self.service.provision()
        with patch.object(self.fake, "chat_postMessage", side_effect=TimeoutError("private data")) as post:
            for _ in range(2):
                self.assertRaises(ReviewRequired, self.service.notify, self.request["id"])
            self.assertEqual(post.call_count, 1)

    def cli_flags(self):
        flags = ["--organization", "example", "--actor", "operator"]
        for name, data in [
            ("approval", encoded(self.data)),
            ("binding", encoded(vars(self.binding))),
            ("key-file", self.device.secret.hex().encode()),
        ]:
            path = self.root / name
            path.write_bytes(data)
            path.chmod(0o600)
            flags.extend(["--" + name, str(path)])
        return flags

    def test_cli_applies_only_reviewed_bytes_and_delivers_only_requested_report(self):
        token = self.root / "bot"
        token.write_text("xoxb-" + str(uuid4()))
        token.chmod(0o600)
        flags = self.cli_flags() + [
            "--token-file",
            str(token),
            "--receipts",
            str(self.root),
            "--apply-sha256",
        ]
        directory = {"resolve": self.resolve, "account": self.account}
        with (
            patch.object(slack, "WebClient", return_value=self.fake) as client,
            patch.object(slack, "_directory", return_value=directory),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            patch.dict(os.environ, MLAI_CHAT_PROJECTS_SLACK_APPLY="1"),
        ):
            self.assertEqual(slack.main(flags + ["0" * 64]), 1)
            client.assert_not_called()
            self.assertEqual(slack.main(flags + [self.approval.digest]), 0)
            self.assertEqual(self.fake.calls, ["create", "invite"])
            self.assertEqual(slack.main(flags + [self.approval.digest, "--report-id", self.request["id"]]), 0)
            self.assertEqual(self.fake.calls, ["create", "invite", "open"])
            self.assertEqual(len(self.fake.messages), 1)
            self.assertEqual(client.call_args.kwargs["retry_handlers"], [])

    def test_cli_preview_is_slack_free_and_apply_gated(self):
        flags = self.cli_flags()
        out = io.StringIO()
        with (
            patch.object(slack, "WebClient") as client,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
            patch.dict(os.environ, MLAI_CHAT_PROJECTS_SLACK_APPLY=""),
        ):
            self.assertEqual(slack.main(flags), 0)
            self.assertEqual(json.loads(out.getvalue())["approval_sha256"], self.approval.digest)
            self.assertEqual(slack.main(flags + ["--apply-sha256", self.approval.digest]), 1)
            client.assert_not_called()
        self.assertNotIn(LEAD, out.getvalue())
