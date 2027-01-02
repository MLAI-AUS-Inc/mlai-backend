"""Roo's manual "your MLAI Wrapped is ready" DM: selection, dry run, once per year and the link."""

import io
import json
from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate
from slack_sdk.errors import SlackApiError

from community_chat import wrapped_roo_notify as notify
from community_chat import wrapped_views as views
from community_chat.onboarding_models import CommunityMemberProfile
from community_chat.wrapped_models import WrappedEvent, WrappedRequest
from core.models import User
from integrations.models import (
    ExternalServiceConnection,
    ExternalServiceConnectionStatus,
    ExternalServiceProvider,
    SlackDmMirrorGrant,
    SlackDmMirrorGrantStatus,
)
from roo.models import PointsAdmin

LINK = "https://chat.mlai.au/wrapped"


def stored(kind="video"):
    return {"key": f"wrapped/r/{kind}", "generation": 1, "content_type": "video/mp4", "size_bytes": 10}


@override_settings(
    COMMUNITY_CHAT_FRONTEND_URL="https://chat.mlai.au",
    COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au",
    COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TMLAI",
    COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO",
    COMMUNITY_CHAT_WRAPPED_YEAR=2026,
    COMMUNITY_CHAT_SIGNUP_ENABLED=True,
)
class WrappedRooNotifyTests(TestCase):
    def setUp(self):
        self.client_mock = Mock()
        self.client_mock.auth_test.return_value = {"ok": True, "team_id": "TMLAI", "user_id": "UROO"}
        self.client_mock.conversations_open.side_effect = lambda users: {"ok": True, "channel": {"id": "D" + users[0]}}
        self.client_mock.chat_postMessage.return_value = {"ok": True, "ts": "100.1"}
        self.sleep = Mock()
        self.enterContext(patch.object(notify, "_roo_client", return_value=self.client_mock))
        self.enterContext(patch.object(notify.time, "sleep", self.sleep))
        self.ada = self.member("ada@example.test", "UADA")
        self.bob = self.member("bob@example.test", "UBOB")
        self.ada_row = self.ready(self.ada)
        self.bob_row = self.ready(self.bob)

    # ------------------------------------------------------------ helpers

    def member(self, email, slack_id, *, grant=True, approved=True):
        user = User.objects.create(email=email, first_name=email.split("@")[0].title())
        CommunityMemberProfile.objects.create(
            user=user, first_name=user.first_name, last_name="Member", status="approved" if approved else "pending",
        )
        if grant:
            connection = ExternalServiceConnection.objects.create(
                user=user, provider=ExternalServiceProvider.SLACK, access_token="xoxp-synthetic",
                external_account_id="TMLAI", status=ExternalServiceConnectionStatus.CONNECTED,
            )
            SlackDmMirrorGrant.objects.create(
                user=user, connection=connection, slack_workspace_id="TMLAI", slack_user_id=slack_id,
                consented_at=timezone.now(),
            )
        return user

    def ready(self, user, **fields):
        values = dict(user=user, year=2026, state="ready", video=stored("video"), poster=stored("poster"),
                      ready_at=timezone.now(), display_name=user.first_name)
        return WrappedRequest.objects.create(**{**values, **fields})

    def run_notify(self, **options):
        return notify.run(**options)

    def posts(self):
        return [call.kwargs for call in self.client_mock.chat_postMessage.call_args_list]

    def reasons(self, result):
        return {entry["email"]: entry["reason"] for entry in result["skipped"]}

    # ------------------------------------------------------------ dry run

    def test_dry_run_lists_ready_members_and_sends_nothing(self):
        result = self.run_notify()
        self.assertEqual(result["mode"], "dry_run")
        self.assertEqual({e["email"] for e in result["would_send"]}, {"ada@example.test", "bob@example.test"})
        self.assertEqual(result["link"], LINK)
        self.client_mock.auth_test.assert_not_called()
        self.client_mock.chat_postMessage.assert_not_called()
        self.ada_row.refresh_from_db()
        self.assertNotIn(notify.NOTICE_KEY, self.ada_row.video)
        self.assertFalse(WrappedEvent.objects.exists())

    def test_command_is_a_dry_run_by_default(self):
        out = io.StringIO()
        call_command("wrapped_roo_notify", stdout=out)
        result = json.loads(out.getvalue())
        self.assertEqual((result["mode"], len(result["would_send"])), ("dry_run", 2))
        self.client_mock.chat_postMessage.assert_not_called()

    # ------------------------------------------------------------ selection

    def test_only_ready_videos_with_a_live_chat_connection_are_selected(self):
        cy = self.member("cy@example.test", "UCY")
        self.ready(cy, state="making", video=None, poster=None, ready_at=None)
        dee = self.member("dee@example.test", "UDEE", grant=False)
        self.ready(dee)
        eve = self.member("eve@example.test", "UEVE")
        SlackDmMirrorGrant.objects.filter(user=eve).update(status=SlackDmMirrorGrantStatus.REVOKED,
                                                         revoked_at=timezone.now())
        self.ready(eve)
        fay = self.member("fay@example.test", "UFAY", approved=False)
        self.ready(fay)
        gus = self.member("gus@example.test", "UGUS")
        self.ready(gus, video={**stored(), "source": "media_intel"}, show_id=None)
        old = self.member("old@example.test", "UOLD")
        self.ready(old, year=2025)
        result = self.run_notify()
        self.assertEqual({e["email"] for e in result["would_send"]}, {"ada@example.test", "bob@example.test"})
        self.assertEqual(self.reasons(result), {
            "dee@example.test": "no_active_chat_connection",
            "eve@example.test": "no_active_chat_connection",
            "fay@example.test": "no_community_access",
            "gus@example.test": "video_not_ready",
        })

    def test_email_targets_only_those_members_and_reports_unmatched(self):
        result = self.run_notify(emails=["ADA@example.test", "nobody@example.test"])
        self.assertEqual([e["email"] for e in result["would_send"]], ["ada@example.test"])
        self.assertEqual(result["unmatched_emails"], ["nobody@example.test"])
        out = io.StringIO()
        call_command("wrapped_roo_notify", "--send", "--email", "bob@example.test", stdout=out)
        self.assertEqual([p["channel"] for p in self.posts()], ["DUBOB"])

    def test_a_blank_email_filter_is_refused_not_widened_to_everyone(self):
        for emails in ([""], ["  "], ["ada@example.test", ""], ["not-an-email"]):
            with self.subTest(emails=emails), self.assertRaises(notify.NotifyError):
                self.run_notify(send=True, emails=emails)
        self.client_mock.chat_postMessage.assert_not_called()

    # ------------------------------------------------------------ send and link

    def test_send_messages_each_member_from_roo_with_only_the_chat_link(self):
        result = self.run_notify(send=True)
        self.assertEqual(result["counts"]["sent"], 2)
        posts = self.posts()
        self.assertEqual({p["channel"] for p in posts}, {"DUADA", "DUBOB"})
        for post in posts:
            text = post["text"]
            self.assertIn("Happy New Year", text)
            self.assertIn("MLAI Wrapped 2026 is ready", text)
            self.assertIn(LINK, text)
            # The fixed Chat page is the only link: no media-intel or storage URL, no file, no other member.
            self.assertEqual(text.count("http"), 1)
            self.assertNotIn("wrapped/r/", text)
            self.assertNotIn("media", text.lower())
            self.assertNotIn("Ada", text)
            self.assertNotIn("Bob", text)
            self.assertFalse(post["unfurl_links"])
            self.assertFalse(post["unfurl_media"])
        self.client_mock.conversations_open.assert_any_call(users=["UADA"])
        # Spaced out to stay friendly to Slack.
        self.sleep.assert_called_once_with(notify.SEND_INTERVAL_SECONDS)
        self.ada_row.refresh_from_db()
        self.assertEqual(self.ada_row.video[notify.NOTICE_KEY]["status"], "sent")
        self.assertEqual(self.ada_row.video["key"], "wrapped/r/video")

    def test_send_refuses_a_link_outside_mlai_chat(self):
        for origin in ("https://media-intel.example.test", "http://chat.mlai.au", "https://chat.mlai.au/x"):
            with self.subTest(origin=origin), self.settings(COMMUNITY_CHAT_FRONTEND_URL=origin):
                with self.assertRaises(notify.NotifyError):
                    self.run_notify(send=True)
        self.client_mock.chat_postMessage.assert_not_called()

    def test_wrong_bot_identity_never_posts(self):
        self.client_mock.auth_test.return_value = {"ok": True, "team_id": "TMLAI", "user_id": "UOTHER"}
        result = self.run_notify(send=True)
        self.assertEqual(result["counts"]["retry"], 2)
        self.client_mock.chat_postMessage.assert_not_called()

    # ------------------------------------------------------------ once per year

    def test_rerun_never_messages_a_member_twice(self):
        self.run_notify(send=True)
        again = self.run_notify(send=True)
        self.assertEqual(again["would_send"], [])
        self.assertEqual(set(self.reasons(again).values()), {"already_notified"})
        self.assertEqual(len(self.posts()), 2)
        self.assertEqual(WrappedEvent.objects.filter(kind=notify.EVENT_KIND).count(), 2)

    def test_a_remade_video_keeps_the_year_guard(self):
        self.run_notify(send=True, emails=["ada@example.test"])
        WrappedRequest.objects.filter(pk=self.ada_row.pk).update(video=stored("video"))
        result = self.run_notify(send=True, emails=["ada@example.test"])
        self.assertEqual(self.reasons(result), {"ada@example.test": "already_notified"})
        self.assertEqual(len(self.posts()), 1)

    def test_ambiguous_post_is_quarantined_not_resent(self):
        self.client_mock.chat_postMessage.side_effect = TimeoutError()
        first = self.run_notify(send=True, emails=["ada@example.test"])
        self.assertEqual(first["counts"]["unknown"], 1)
        self.client_mock.chat_postMessage.side_effect = None
        second = self.run_notify(send=True, emails=["ada@example.test"])
        self.assertEqual(self.reasons(second), {"ada@example.test": "already_notified"})
        self.assertEqual(self.client_mock.chat_postMessage.call_count, 1)

    def test_rate_limit_retries_later_with_the_same_message_id(self):
        self.client_mock.chat_postMessage.side_effect = [
            SlackApiError("rate limited", {"error": "ratelimited"}), {"ok": True, "ts": "100.2"},
        ]
        first = self.run_notify(send=True, emails=["ada@example.test"])
        self.assertEqual(first["counts"]["retry"], 1)
        self.assertEqual(self.reasons(self.run_notify(emails=["ada@example.test"])),
                         {"ada@example.test": "retry_backoff"})
        later = timezone.now() + timedelta(minutes=2)
        with patch.object(notify.timezone, "now", return_value=later):
            second = self.run_notify(send=True, emails=["ada@example.test"])
        self.assertEqual(second["counts"]["sent"], 1)
        ids = [p["client_msg_id"] for p in self.posts()]
        self.assertEqual(len(set(ids)), 1)

    def test_limit_defers_the_rest_to_the_next_run(self):
        result = self.run_notify(send=True, limit=1)
        self.assertEqual((result["counts"]["sent"], result["counts"]["deferred"]), (1, 1))
        self.assertEqual(self.run_notify(send=True)["counts"]["sent"], 1)
        self.assertEqual(len(self.posts()), 2)

    # ------------------------------------------------------------ admin endpoint

    def call(self, user, data):
        request = APIRequestFactory().post("/x/", data, format="json")
        force_authenticate(request, user=user)
        request.community_chat_client_id = "mlai-chat-desktop"
        request.community_chat_platform = "macos"
        response = views.AdminWrappedRooNotifyView.as_view(throttle_classes=[])(request)
        response.render()
        return response

    def test_admin_endpoint_is_a_dry_run_unless_send_is_true(self):
        operator = User.objects.create(email="op@example.test", slack_id="UOP")
        PointsAdmin.objects.create(slack_user_id="UOP", user=operator, role="admin")
        with patch("community_chat.admin_views.is_mlai_admin_request", return_value=True):
            dry = self.call(operator, {})
            self.assertEqual((dry.status_code, dry.data["mode"]), (200, "dry_run"))
            self.client_mock.chat_postMessage.assert_not_called()
            self.assertEqual(self.call(operator, {"send": "yes"}).status_code, 400)
            sent = self.call(operator, {"send": True, "emails": ["ada@example.test"]})
        self.assertEqual((sent.status_code, sent.data["counts"]["sent"]), (200, 1))
        self.assertEqual(WrappedEvent.objects.get(kind=notify.EVENT_KIND).actor, operator)

    def test_admin_endpoint_refuses_non_admins(self):
        with patch("community_chat.admin_views.is_mlai_admin_request", return_value=False):
            self.assertEqual(self.call(self.ada, {"send": True}).status_code, 403)
        self.client_mock.chat_postMessage.assert_not_called()
