"""Owner-only membership, signed state transitions and Slack drift with synthetic data."""

import hashlib
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from coincurve import PrivateKey

from integrations.services.chat_projects.binding import ReviewRequired, decoded, encoded
from integrations.services.chat_projects.membership_relay import ORIGIN, OwnerRelay
from integrations.services.chat_projects.membership_review import Review
from integrations.services.chat_projects.membership_slack import MembershipSync
from integrations.services.chat_projects.relay import sign
from integrations.tests_project_slack import (
    BOT,
    BUILDER,
    CLIENT,
    LEAD,
    ROOM,
    TEAM,
    FakeSlack,
    pub,
)


def digest(body):
    return hashlib.sha256(encoded(body)).hexdigest()


class Slack(FakeSlack):
    def conversations_kick(self, *, channel, user):
        assert channel == ROOM
        self.calls.append("kick")
        self.members.remove(user)
        return {"ok": True}


class MembershipTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.relay, self.device, client, builder = [PrivateKey() for _ in range(4)]
        self.owner, self.client, self.builder = map(pub, (self.device, client, builder))
        self.team, self.project = str(uuid4()), str(uuid4())
        self.roster = {self.owner: "owner"}
        self.access = None
        self.version = 7
        self.private = True
        self.scoped = False
        self.posts = []
        self.fake = Slack()
        self.source = {
            "community_id": str(uuid4()),
            "channel_id": self.team,
            "project": self.project,
            "device": self.owner,
            "relay": pub(self.relay),
            "actor": "operator",
            "organization": "test",
            "expires_at": int(time.time()) + 500,
            "version": self.version,
            "action": "chat",
            "lead": self.owner,
            "clients": [self.client],
            "builders": [self.builder],
        }
        self.evidence = {
            "community_id": self.source["community_id"],
            "channel_id": self.team,
            "project": self.project,
            "device": self.client,
            "allow_project_history": True,
            "allow_private_slack": True,
            "owner_confirmation": "Confirmed for this project",
        }
        self.extra = {
            "workspace": TEAM,
            "bot": BOT,
            "name": "project-example",
            "channel": None,
            "previous_approval": None,
            "remove": [],
            "existing_channels_reviewed": True,
            "members": {self.owner: LEAD, self.client: CLIENT, self.builder: BUILDER},
        }

    def load(self):
        key = digest(self.evidence)
        proof = self.root / f"client-{key}.evidence"
        proof.write_bytes(encoded(self.evidence))
        proof.chmod(0o600)
        self.source["client_confirmations"] = {self.client: key}
        file = self.root / "review.json"
        file.write_bytes(encoded(self.source))
        file.chmod(0o600)
        review, approval, extra = Review.load(file, "test", "operator")
        relay = OwnerRelay(review, self.device)
        relay._send = self.send
        return relay, approval, extra

    def send(self, url, data):
        if url == ORIGIN + "/events":
            self.posts.append(data)
            if data["kind"] == 44005:
                self.access = decoded(data["content"])["access"]
                self.scoped = True
                self.version += 1
            else:
                self.assertTrue(self.scoped)
                self.assertEqual(data["kind"], 9000)
                self.roster[data["tags"][1][1]] = data["tags"][2][1]
            return {"event_id": data["id"], "accepted": True}
        self.assertEqual(url, ORIGIN + "/query")
        query = data[0]
        kind = query["kinds"][0]
        self.assertEqual(query["authors"], [pub(self.relay)])
        tags = [["d", self.team]]
        content = ""
        if kind == 39000:
            tags += [["private" if self.private else "public"], ["t", "tracker"], ["closed"]]
        elif kind == 39002:
            tags += [["p", device, "", role] for device, role in self.roster.items()]
        else:
            self.assertEqual(query["#h"], [self.team])
            row = (
                {"id": self.team, "project_scoped": self.scoped, "version": 1}
                if kind == 39100
                else {"id": self.project, "access": self.access, "version": self.version, "archived_at": None}
            )
            tags = [["h", self.team], ["d", row["id"]], ["v", str(row["version"])]]
            content = encoded(row).decode()
        return [sign(self.relay, kind, tags, content)]

    def test_signed_chat_preview_and_separate_admission(self):
        relay, _, _ = self.load()
        plan = relay.plan()
        self.assertEqual([c["kind"] for c in plan["commands"]], [44005, 9000, 9000])
        self.assertTrue(plan["scope_team"])
        devices = decoded(plan["commands"][0]["content"])["audience_review"]["devices"]
        self.assertEqual([d["role"] for d in devices], ["current", "guest", "member"])
        self.assertEqual(devices[1]["client_confirmation_sha256"], digest(self.evidence))
        with patch.dict(os.environ, MLAI_PROJECT_MEMBERSHIP_APPLY="slack"):
            self.assertRaises(ReviewRequired, relay.apply, plan, digest(plan))
        with patch.dict(os.environ, MLAI_PROJECT_MEMBERSHIP_APPLY="chat"):
            self.assertRaises(ReviewRequired, relay.apply, plan, "0" * 64)
            self.assertEqual(self.posts, [])
            result = relay.apply(plan, digest(plan))
        self.assertEqual(result, {"version": 8, "confirmed": 3})
        self.assertEqual(self.roster, {self.owner: "owner", self.client: "guest", self.builder: "member"})
        self.source["version"] = 8
        self.assertEqual(self.load()[0].plan()["commands"], [])
        del self.roster[self.builder]
        self.assertEqual([c["kind"] for c in self.load()[0].plan()["commands"]], [9000])

    def test_stale_version_or_invalid_metadata_blocks_apply(self):
        relay, _, _ = self.load()
        plan = relay.plan()
        with patch.dict(os.environ, MLAI_PROJECT_MEMBERSHIP_APPLY="chat"):
            self.private = False
            self.assertRaises(ReviewRequired, relay.apply, plan, digest(plan))
            self.private = True
            self.version += 1
            self.assertRaises(ReviewRequired, relay.apply, plan, digest(plan))
        self.assertEqual(self.posts, [])

    def test_no_invite_if_scoping_unconfirmed(self):
        relay, _, _ = self.load()
        plan = relay.plan()

        def lost_scope(url, data):
            result = self.send(url, data)
            if url.endswith("/events"):
                self.scoped = False
            return result

        relay._send = lost_scope
        with patch.dict(os.environ, MLAI_PROJECT_MEMBERSHIP_APPLY="chat"):
            self.assertRaises(ReviewRequired, relay.apply, plan, digest(plan))
        self.assertEqual([e["kind"] for e in self.posts], [44005])

    def test_reject_expired_replayed_or_unconfirmed_client(self):
        for field, value in [
            ("project", str(uuid4())),
            ("device", self.builder),
            ("owner_confirmation", " "),
            ("owner_confirmation", "<placeholder>"),
            ("owner_confirmation", "Pending"),
            ("allow_project_history", False),
        ]:
            with patch.dict(self.evidence, {field: value}):
                self.assertRaises(ReviewRequired, self.load)
        self.source["expires_at"] = 1
        self.assertRaises(ReviewRequired, self.load)

    def sync(self):
        self.source.update(action="slack", slack=self.extra)
        relay, approval, _ = self.load()
        self.access = relay.binding.access
        self.scoped = True
        self.roster = {self.owner: "owner", self.client: "guest", self.builder: "member"}

        def account(*, buzz_pubkey, slack_workspace_id):
            return {
                "public_key": buzz_pubkey,
                "user_profile_id": buzz_pubkey,
                "slack_user_id": approval.members[buzz_pubkey],
            }

        def resolve(**kw):
            key = kw["buzz_pubkey"]
            return {
                **kw,
                "identity_source": "mlai_account",
                "user_profile_id": key,
                "slack_user_id": approval.members[key],
            }

        return MembershipSync(relay, approval, self.fake, self.root, resolve=resolve, account=account)

    def test_unverified_device_blocks_slack_before_any_write(self):
        service = self.sync()
        del self.roster[self.builder]
        self.assertRaises(ReviewRequired, service.reconcile, self.extra)
        self.roster[self.builder] = "guest"
        self.assertRaises(ReviewRequired, service.reconcile, self.extra)
        self.assertFalse(self.fake.calls)
        self.evidence["allow_private_slack"] = False
        self.assertRaises(ReviewRequired, self.sync)

    @patch.dict(os.environ, MLAI_PROJECT_MEMBERSHIP_APPLY="slack")
    def test_private_provision_and_verified_removal_before_new_invites(self):
        service = self.sync()
        plan = service.reconcile(self.extra)
        self.assertEqual(plan["invite"], 3)
        self.assertEqual(self.fake.calls, [])
        result = service.reconcile(self.extra, plan["plan_sha256"])
        self.assertEqual(result["added"], 3)
        self.assertEqual(self.fake.calls, ["create", "invite"])
        previous = result["approval_sha256"]
        self.extra.update(channel=ROOM)
        self.version += 1
        self.source.update(version=self.version, builders=[])
        del self.extra["members"][self.builder]
        self.fake.members.remove(LEAD)
        revised = self.sync()
        self.assertRaises(ReviewRequired, revised.reconcile, self.extra)
        self.extra.update(previous_approval=previous, remove=[BUILDER])
        revised = self.sync()
        self.fake.members.append("U98765432")
        self.assertRaises(ReviewRequired, revised.reconcile, self.extra)
        self.fake.members.pop()
        preview = revised.reconcile(self.extra)
        self.assertEqual((preview["remove"], preview["invite"]), (1, 1))
        self.assertRaises(ReviewRequired, revised.reconcile, self.extra, plan["plan_sha256"])
        result = revised.reconcile(self.extra, preview["plan_sha256"])
        self.assertEqual((result["added"], result["removed"]), (1, 1))
        self.assertEqual(self.fake.calls, ["create", "invite", "kick", "invite"])
        self.assertEqual(set(self.fake.members), {BOT, LEAD, CLIENT})

    def test_existing_channel_requires_receipt_and_stale_digest_never_creates(self):
        service = self.sync()
        self.assertRaises(ReviewRequired, service.reconcile, self.extra, "0" * 64)
        self.extra["channel"] = ROOM
        self.assertRaises(ReviewRequired, service.reconcile, self.extra)
        self.assertEqual(self.fake.calls, [])
