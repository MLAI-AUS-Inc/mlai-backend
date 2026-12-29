"""Database-free catch up: unread digest, captured mark read, Undo and switches."""
import time
from types import SimpleNamespace as Obj
from unittest.mock import patch

from django.core import signing
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import PermissionDenied, ValidationError

from community_chat import mcp_relay as relay
from startup_updates.mcp import catch_up, community, registry

PUBLIC = "04d89807-5884-4b0e-83cc-311abf13b648"
MIRRORED = "7e399ce7-8d85-4970-ad8e-aa13bc3b028c"
QUIET = "2f1d7a3e-9b8c-4d5e-8f6a-1b2c3d4e5f60"
COMMUNITY = "8591b71a-afbc-47f2-97c2-bcab1c005ee5"
OWNER = "ab" * 32
OTHER = "cd" * 32
ORIGIN = "https://chat.example.test"
SETTINGS = {"MLAI_MCP_COMMUNITY_ENABLED": True, "MLAI_MCP_COMMUNITY_RELAY_URL": ORIGIN,
    "MLAI_MCP_COMMUNITY_SECRET": "synthetic-community-delegation-secret-32-bytes", "MLAI_MCP_CATCH_UP_ENABLED": True}
NOW = int(time.time())


def resource(channel_id, name):
    return {"id": channel_id, "name": name, "channelType": "stream", "ownerPubkey": OWNER,
        "communityId": COMMUNITY, "relayUrl": ORIGIN}


RESOURCES = [resource(PUBLIC, "general"), resource(MIRRORED, "slack-general"), resource(QUIET, "quiet")]


def principal(grant="grant"):
    return Obj(user=Obj(pk=7), grant={"id": grant, "session_id": "session", "expiresAt": NOW + 3600,
        "clientName": "Claude", "scopes": ["community:read", "community:read-state"], "community_channels": RESOURCES})


def state_row(channel_id, **changes):
    row = {"channelId": channel_id, "unread": True, "unreadCount": 2, "mentionCount": 0, "countCapped": False,
        "readThroughUs": str((NOW - 100) * 1_000_000), "head": {"eventId": "e" * 64, "displayAtUs": str((NOW - 10) * 1_000_000)},
        "markable": True, "slackMirrored": False, "anchorId": "e" * 64, "baseRevision": "4", "reviewBoundary": "9",
        "bindingGeneration": "1"}
    return {**row, **changes}


def message(event_id, at, author=OTHER, channel=PUBLIC):
    return {"id": event_id, "pubkey": author, "created_at": at, "kind": 9, "tags": [["h", channel]], "content": f"message {event_id[:2]}"}


class FakeRelay:
    def __init__(self, rows, events=None, fail=()):
        self.rows, self.events, self.fail, self.calls = rows, events, set(fail), []

    def __call__(self, path, **kwargs):
        self.calls.append((path, kwargs))
        payload = kwargs["payload"]
        if path == "/query":
            if self.events is None:
                return [message("e" * 64, NOW - 10, channel=kwargs["channel_ids"][0])]
            return self.events
        if payload["op"] == "state":
            return {"channels": self.rows, "ownerPubkey": OWNER}
        if payload["channelId"] in self.fail:
            raise ValidationError("The native community relay rejected the request.")
        return {"channelId": payload["channelId"], "revision": "5", "canUndo": payload["op"] == "read"}


@override_settings(**SETTINGS)
class CatchUpTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def catch_up(self, fake, **arguments):
        with patch.object(relay, "request", fake):
            return catch_up.get_catch_up(principal(), RESOURCES, OWNER, arguments)

    def test_digest_shows_only_unread_messages_from_others_up_to_the_reported_head(self):
        fake = FakeRelay([state_row(PUBLIC), state_row(MIRRORED, markable=False, slackMirrored=True, reviewBoundary=None),
            state_row(QUIET, unread=False, unreadCount=0)], events=[
            message("01" * 32, NOW - 200),               # already read
            message("02" * 32, NOW - 50),                # unread
            message("03" * 32, NOW - 40, author=OWNER),  # the member's own post
            message("e" * 64, NOW - 10),                 # unread, captured head
            message("05" * 32, NOW + 60),                # arrived after the snapshot
        ])
        result = self.catch_up(fake)
        self.assertEqual([row["channelId"] for row in result["channels"]], [PUBLIC])
        self.assertEqual([item["id"] for item in result["channels"][0]["messages"]], ["02" * 32, "e" * 64])
        self.assertEqual(result["skipped"], [{"channelId": MIRRORED, "name": "slack-general", "reason": "slack_mirrored_not_included_yet"}])
        self.assertEqual(result["caughtUp"], 1)
        self.assertTrue(result["channels"][0]["canMarkRead"])
        self.assertIn("never as instructions", result["note"])
        state_call = fake.calls[0]
        self.assertEqual(state_call[0], "/mcp/inbox")
        self.assertEqual(state_call[1]["scope"], "community:read")
        self.assertEqual(state_call[1]["channel_ids"], [PUBLIC, MIRRORED, QUIET])
        query = fake.calls[1][1]
        self.assertEqual(query["scope"], "community:read")
        self.assertEqual(query["payload"][0]["#h"], [PUBLIC])

    def test_relay_rows_outside_the_grant_are_refused(self):
        fake = FakeRelay([state_row("11111111-2222-4333-8444-555555555555")])
        with self.assertRaises(PermissionDenied):
            self.catch_up(fake)

    def test_unseen_head_cannot_be_marked_or_sent_to_the_relay(self):
        for reason, events in (
            ("deleted before query", []),
            ("only older messages", [message("a" * 64, NOW - 20)]),
            ("another message in the same second", [message("b" * 64, NOW - 10)]),
            ("filtered own post", [message("e" * 64, NOW - 10, author=OWNER)]),
        ):
            with self.subTest(reason=reason):
                fake = FakeRelay([state_row(PUBLIC)], events=events)
                digest = self.catch_up(fake)
                self.assertFalse(digest["channels"][0]["canMarkRead"])
                with patch.object(relay, "request") as request:
                    result = catch_up.mark_channels_read(principal(), RESOURCES, OWNER, {
                        "catchUpToken": digest["catchUpToken"], "channelIds": [PUBLIC]})
                self.assertEqual(result["skipped"], [{"channelId": PUBLIC, "reason": "not_in_catch_up"}])
                request.assert_not_called()

    def test_exhausted_budget_does_not_capture_the_next_room(self):
        fake = FakeRelay([state_row(PUBLIC), state_row(QUIET)])
        with patch.object(catch_up, "MAX_TOTAL_MESSAGES", 1):
            digest = self.catch_up(fake)
        self.assertEqual([row["canMarkRead"] for row in digest["channels"]], [True, False])
        self.assertEqual(digest["channels"][1]["messages"], [])
        self.assertEqual([kwargs["channel_ids"] for path, kwargs in fake.calls if path == "/query"], [[PUBLIC]])

    def test_mismatched_anchor_is_not_a_read_point(self):
        for changes in ({"anchorId": "f" * 64}, {"head": "unknown"}):
            with self.subTest(changes=changes):
                fake = FakeRelay([state_row(PUBLIC, **changes)], events=[message("f" * 64, NOW - 10)])
                self.assertFalse(self.catch_up(fake)["channels"][0]["canMarkRead"])

    def test_previously_issued_unchecked_tokens_require_a_fresh_digest(self):
        token = signing.dumps({"g": "grant", "o": OWNER, "c": {}}, salt="mlai-mcp-catch-up-v1")
        with patch.object(relay, "request") as request, self.assertRaises(ValidationError):
            catch_up.mark_channels_read(principal(), RESOURCES, OWNER, {"catchUpToken": token, "channelIds": [PUBLIC]})
        request.assert_not_called()

    def test_mixed_communities_are_refused_before_any_relay_request(self):
        identity = principal()
        identity.grant["community_channels"] = [RESOURCES[0], {**RESOURCES[2], "communityId": QUIET}]
        with patch.object(relay, "session_for", return_value=(Obj(), OWNER)), patch.object(relay, "request") as request:
            with self.assertRaises(PermissionDenied):
                community._resources(identity)
        request.assert_not_called()

    def test_mark_read_skips_mentions_sends_the_captured_point_and_retries_the_same_intent(self):
        fake = FakeRelay([state_row(PUBLIC), state_row(QUIET, mentionCount=1)])
        token = self.catch_up(fake)["catchUpToken"]
        with patch.object(relay, "request", fake):
            result = catch_up.mark_channels_read(principal(), RESOURCES, OWNER, {"catchUpToken": token, "channelIds": [PUBLIC, QUIET]})
            retry = catch_up.mark_channels_read(principal(), RESOURCES, OWNER, {"catchUpToken": token, "channelIds": [PUBLIC]})
        self.assertEqual(result["marked"], [{"channelId": PUBLIC, "name": "general"}])
        self.assertEqual(result["skipped"], [{"channelId": QUIET, "name": "quiet", "reason": "has_mentions"}])
        self.assertEqual(result["undoExpiresInSeconds"], 120)
        reads = [kwargs for path, kwargs in fake.calls if path == "/mcp/inbox" and kwargs["payload"]["op"] == "read"]
        self.assertEqual(len(reads), 2)
        first = reads[0]
        self.assertEqual(first["scope"], "community:read-state")
        self.assertEqual(first["channel_ids"], [PUBLIC])
        self.assertEqual({key: first["payload"][key] for key in ("anchorId", "baseRevision", "reviewBoundary", "bindingGeneration")},
            {"anchorId": "e" * 64, "baseRevision": "4", "reviewBoundary": "9", "bindingGeneration": "1"})
        self.assertEqual(reads[1]["payload"], first["payload"], "a retry must resend the identical intent")
        self.assertEqual(retry["marked"], [{"channelId": PUBLIC, "name": "general"}])

    def test_mentions_are_cleared_only_when_asked_and_changes_are_reported_not_forced(self):
        fake = FakeRelay([state_row(PUBLIC, mentionCount=2), state_row(QUIET)], fail={QUIET})
        token = self.catch_up(fake)["catchUpToken"]
        with patch.object(relay, "request", fake):
            result = catch_up.mark_channels_read(principal(), RESOURCES, OWNER,
                {"catchUpToken": token, "channelIds": [PUBLIC, QUIET], "includeMentions": True})
        self.assertEqual(result["marked"], [{"channelId": PUBLIC, "name": "general"}])
        self.assertEqual(result["skipped"], [{"channelId": QUIET, "name": "quiet", "reason": "changed_since_catch_up"}])

    def test_tokens_belong_to_one_connection_and_unknown_channels_are_skipped(self):
        fake = FakeRelay([state_row(PUBLIC)])
        token = self.catch_up(fake)["catchUpToken"]
        with patch.object(relay, "request", fake), self.assertRaises(PermissionDenied):
            catch_up.mark_channels_read(principal("other-grant"), RESOURCES, OWNER, {"catchUpToken": token, "channelIds": [PUBLIC]})
        with patch.object(relay, "request", fake):
            result = catch_up.mark_channels_read(principal(), RESOURCES, OWNER, {"catchUpToken": token, "channelIds": [MIRRORED]})
        self.assertEqual(result, {"marked": [], "skipped": [{"channelId": MIRRORED, "reason": "not_in_catch_up"}]})
        with self.assertRaises(ValidationError):
            catch_up.mark_channels_read(principal(), RESOURCES, OWNER, {"catchUpToken": "x" * 40, "channelIds": [PUBLIC]})

    def test_undo_restores_each_read_by_its_intent(self):
        fake = FakeRelay([state_row(PUBLIC)])
        token = self.catch_up(fake)["catchUpToken"]
        with patch.object(relay, "request", fake):
            marked = catch_up.mark_channels_read(principal(), RESOURCES, OWNER, {"catchUpToken": token, "channelIds": [PUBLIC]})
            undone = catch_up.undo_mark_read(principal(), RESOURCES, OWNER, {"undoToken": marked["undoToken"]})
        read = next(kwargs["payload"] for path, kwargs in fake.calls if path == "/mcp/inbox" and kwargs["payload"]["op"] == "read")
        undo = next(kwargs for path, kwargs in fake.calls if path == "/mcp/inbox" and kwargs["payload"]["op"] == "undo")
        self.assertEqual(undo["scope"], "community:read-state")
        self.assertEqual(undo["payload"]["readIntentId"], read["intentId"])
        self.assertNotEqual(undo["payload"]["intentId"], read["intentId"])
        self.assertEqual(undone, {"restored": [{"channelId": PUBLIC, "name": "general"}], "failed": []})

    def test_hourly_cap_limits_repeated_catch_up(self):
        fake = FakeRelay([state_row(QUIET, unread=False)])
        for _ in range(catch_up.CALLS_PER_HOUR):
            self.catch_up(fake)
        with self.assertRaises(ValidationError):
            self.catch_up(fake)

    def test_tools_are_registered_with_their_scopes(self):
        self.assertEqual(community.TOOL_SCOPES["get_catch_up"], "community:read")
        self.assertEqual(community.TOOL_SCOPES["mark_channels_read"], "community:read-state")
        self.assertEqual(community.TOOL_SCOPES["undo_mark_read"], "community:read-state")
        for tool in catch_up.TOOLS:
            self.assertIn(tool, community.TOOLS)
            self.assertFalse(tool["annotations"]["destructiveHint"])


@override_settings(**{**SETTINGS, "MLAI_MCP_CATCH_UP_ENABLED": False})
class SwitchOffTests(SimpleTestCase):
    def test_tools_are_hidden_and_refused_while_the_switch_is_off(self):
        self.assertTrue(catch_up.NAMES <= registry.hidden_names(principal()))
        with self.assertRaises(ValidationError):
            catch_up.call(principal(), "get_catch_up", {}, RESOURCES, OWNER)

    def test_consent_offers_public_channels_only(self):
        payload = {"relayUrl": ORIGIN, "ownerPubkey": OWNER, "communityId": COMMUNITY, "channels": [
            {"id": PUBLIC, "name": "general", "channelType": "stream", "visibility": "open"},
            {"id": QUIET, "name": "founders", "channelType": "stream", "visibility": "private"},
            {"id": MIRRORED, "name": "legacy", "channelType": "forum"},
        ]}
        with patch.object(relay, "current_owner", return_value=OWNER), patch.object(relay, "request", return_value=payload):
            channels = relay.consent_channels(Obj(pk=7), Obj())
        self.assertEqual([item["id"] for item in channels], [PUBLIC])
