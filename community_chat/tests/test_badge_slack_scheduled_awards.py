"""Slack-signed ingress, real durable workers, reviewed catch-up and the production daily runner."""

import hashlib
import hmac
import json
import tempfile
import time
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.tests.badge_rule_support import make_user
from community_chat.volunteer.badges import (
    daily,
    keys,
    member,
    slack_facts,
    slack_public_sync,
)
from community_chat.volunteer.badges.rules import REGISTRY
from community_chat.volunteer.badges.state import start_of_local_day
from community_chat.volunteer.models import VolunteerSourceReceipt
from core.scheduling import run_runners
from integrations.services.message_sync.inbox import process_inbox_once
from roo.models import Ledger

TEAM, APP, ROOM = "TTEST", "ABOT", "CPUBLIC"
RULES = "chat.channel_adopted,chat.thread_three_repliers"


@override_settings(
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="slack-fixture",
    MESSAGE_SYNC_ENABLED=True,
    COMMUNITY_CHAT_BADGE_SLACK_ENABLED=True,
    COMMUNITY_CHAT_BADGE_SLACK_AUTO_JOIN=True,
    MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=TEAM,
    COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID=TEAM,
    MESSAGE_SYNC_SLACK_APP_ID=APP,
    MESSAGE_SYNC_SLACK_USER_APP_ID="APRIVATE",
    SLACK_BRIDGE_BOT_TOKEN="fixture-bot",
    SLACK_BRIDGE_SIGNING_SECRET="fixture-signing-secret",
    SLACK_BRIDGE_BOT_USER_ID="UBOT",
    COMMUNITY_CHAT_BADGES_DAILY_ENABLED=False,
)
class PublicSlackScheduledAwards(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.api = APIClient()
        self.now = timezone.now()
        self.created = self.now - timedelta(hours=2)
        self.members = [make_user(slack_id=f"UHUMAN{n}") for n in range(7)]
        self.room = {
            "id": ROOM,
            "is_channel": True,
            "is_private": False,
            "is_shared": False,
            "is_ext_shared": False,
            "is_archived": False,
            "context_team_id": TEAM,
            "shared_team_ids": [TEAM],
            "is_member": True,
            "created": int(self.created.timestamp()),
            "creator": "UHUMAN0",
        }
        self.client = Mock()
        self.client.auth_test.return_value = {
            "ok": True,
            "team_id": TEAM,
            "user_id": "UBOT",
            "bot_id": "BBOT",
        }
        self.client.conversations_list.return_value = {"ok": True, "channels": []}
        self.client.conversations_info.side_effect = lambda **_: {
            "ok": True,
            "channel": {
                **self.room,
                "is_member": self.client.conversations_join.called,
            },
        }
        self.client.conversations_join.return_value = {"ok": True, "channel": self.room}
        self.event_number = 0

    def signed(self, event, *, bad_signature=False):
        self.event_number += 1
        payload = {
            "type": "event_callback",
            "team_id": TEAM,
            "api_app_id": APP,
            "event_id": f"EvtFixture{self.event_number}",
            "event": event,
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        stamp = str(int(time.time()))
        signature = hmac.new(
            b"fixture-signing-secret",
            b"v0:" + stamp.encode() + b":" + raw,
            hashlib.sha256,
        ).hexdigest()
        response = self.api.post(
            reverse("community_bridge_slack_events"),
            raw,
            content_type="application/json",
            HTTP_X_SLACK_REQUEST_TIMESTAMP=stamp,
            HTTP_X_SLACK_SIGNATURE="v0=" + ("bad" if bad_signature else signature),
        )
        if bad_signature:
            self.assertEqual(response.status_code, 403)
            self.assertEqual(process_inbox_once(), 0)
        else:
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["status"], "queued")
            self.assertEqual(process_inbox_once(), 1)

    def scheduled(self, at):
        from core.management.commands import run_scheduled_discovery as command

        selected = {"volunteer_badges_slack_rooms", "volunteer_badges_daily"}

        def run_badge_lanes(runners):
            return run_runners(
                (name, runner) for name, runner in runners if name in selected
            )

        with (
            patch.object(command, "run_runners", side_effect=run_badge_lanes),
            patch.object(
                slack_public_sync.SlackBridgeClient,
                "get_client",
                return_value=self.client,
            ),
            patch.object(timezone, "now", return_value=at),
        ):
            out = StringIO()
            call_command("run_scheduled_discovery", stdout=out)
        result = json.loads(out.getvalue())
        self.assertEqual(set(result), selected)
        self.assertNotEqual(
            result["volunteer_badges_slack_rooms"]["status"], "waiting", result
        )
        return result["volunteer_badges_daily"]

    def command(self, *args):
        out = StringIO()
        call_command("backfill_volunteer_badges", *args, stdout=out)
        return json.loads(out.getvalue())

    def source(self, person, minutes, *, root=None):
        ts = slack_facts.source_ts(self.created + timedelta(minutes=minutes))
        data = {"type": "message", "user": f"UHUMAN{person}", "ts": ts}
        if root:
            data["thread_ts"] = slack_facts.source_ts(
                self.created + timedelta(minutes=root)
            )
        return data

    def test_real_signed_inbox_scanner_backfill_then_auto_daily_are_idempotent(self):
        self.scheduled(
            self.now - timedelta(hours=8)
        )  # Empty directory before the new room exists.
        birth = {
            "type": "channel_created",
            "channel": {
                "id": ROOM,
                "created": self.room["created"],
                "creator": "UHUMAN0",
            },
        }
        self.signed(birth, bad_signature=True)
        self.signed(birth)
        # The bot joins a newly discovered room. At least one responder is known only
        # through Slack's cursor-exhausted history/replies API, never a synthetic counter.
        self.client.conversations_list.return_value = {
            "ok": True,
            "channels": [{**self.room, "is_member": False}],
        }
        historical_root = self.source(0, 5)
        self.client.conversations_history.return_value = {
            "ok": True,
            "messages": [{**historical_root, "reply_count": 3}],
        }
        self.client.conversations_replies.return_value = {
            "ok": True,
            "messages": [
                historical_root,
                *[self.source(n, 10 + n, root=5) for n in (1, 2, 3)],
            ],
        }
        self.scheduled(self.now)
        self.client.conversations_join.assert_called_once_with(channel=ROOM)
        self.client.conversations_replies.assert_called_once()
        self.assertEqual(slack_facts.slack_qualifying("chat.thread").count(), 1)
        for n in range(1, 6):
            self.signed(
                {
                    "type": "member_joined_channel",
                    "channel": ROOM,
                    "channel_type": "C",
                    "user": f"UHUMAN{n}",
                    "event_ts": slack_facts.source_ts(
                        self.created + timedelta(minutes=1, seconds=n)
                    ),
                }
            )
        self.assertEqual(slack_facts.slack_qualifying("chat.channel").count(), 1)
        self.assertFalse(
            VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN).exists()
        )

        reviewer = make_user(is_superuser=True)
        with tempfile.TemporaryDirectory() as directory:
            plan = self.command(
                "--rules",
                RULES,
                "--until",
                (self.now - timedelta(minutes=40)).isoformat(),
                "--allow-short-shadow",
                RULES,
                "--out",
                directory,
            )
            self.assertEqual(plan["by_badge"], {"chat.channel": 1, "chat.thread": 1})
            args = (
                "--apply",
                "--sha256",
                plan["sha256"],
                "--plan",
                plan["plan"],
                "--reviewer-id",
                str(reviewer.pk),
                "--allow-short-shadow",
                RULES,
            )
            self.assertEqual(self.command(*args)["created"], 2)
            self.assertEqual(self.command(*args)["created"], 0)
            self.assertEqual(member.unseen(self.members[0])["catch_up"], {"count": 2})

        # A different owner earns the third-replier milestone after the reviewed cutover.
        for data in [
            self.source(6, 90),
            *[self.source(n, 95 + n, root=90) for n in (1, 2, 3)],
        ]:
            self.signed({**data, "channel": ROOM, "channel_type": "channel"})
        self.assertEqual(slack_facts.slack_qualifying("chat.thread").count(), 2)
        self.client.conversations_list.return_value = {
            "ok": True,
            "channels": [self.room],
        }
        new_root = self.source(6, 90)
        self.client.conversations_history.return_value["messages"].append(
            {**new_root, "reply_count": 3}
        )
        by_ts = {
            historical_root["ts"]: self.client.conversations_replies.return_value[
                "messages"
            ],
            new_root["ts"]: [
                new_root,
                *[self.source(n, 95 + n, root=90) for n in (1, 2, 3)],
            ],
        }
        self.client.conversations_replies.side_effect = lambda ts, **kw: {
            "ok": True,
            "messages": by_ts[ts],
        }
        tomorrow = start_of_local_day(self.now) + timedelta(days=1, hours=8)
        with (
            self.settings(
                COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True,
                COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True,
            ),
            patch.object(
                daily,
                "ordered_rules",
                return_value=[REGISTRY[r] for r in RULES.split(",")],
            ),
            patch.object(daily, "delivery_enabled", return_value=False),
        ):
            result = self.scheduled(tomorrow)
            self.assertEqual(result["counts"].get("created"), 1, result)
            self.scheduled(tomorrow + timedelta(minutes=1))
        self.assertEqual(
            [badge["id"] for badge in member.unseen(self.members[6])["badges"]],
            ["chat.thread"],
        )
        self.assertEqual(
            VolunteerSourceReceipt.objects.filter(
                origin=keys.ORIGIN, status=keys.AWARDED
            ).count(),
            3,
        )
        self.assertFalse(Ledger.objects.exists())
