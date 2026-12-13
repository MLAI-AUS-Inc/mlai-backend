"""Playback reuses a fresh Slack share proof instead of re-proving every range."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from integrations.models import CommunityBridgeChannel, CommunityBridgePlatform, SlackDmMirrorGrant
from integrations.services.message_sync.scheduler import BudgetDeferred

from .test_link_previews import VIDEO_FILE, _FakeRangeResponse, _SlackPreviewTestBase

SLACK = "integrations.services.slack_dm_mirror._invoke_slack_with_locked_connection"
BYTES = "community_chat.slack_file_previews.requests.Session.get"
SLEEP = "community_chat.slack_file_streams.time.sleep"


class _Refused(_FakeRangeResponse):
    def __init__(self, status_code):
        super().__init__(body=b"", status_code=status_code)

    def raise_for_status(self):
        import requests

        error = requests.HTTPError(f"{self.status_code}")
        error.response = self
        raise error


@override_settings(SLACK_BRIDGE_BOT_TOKEN="xoxb-test", MESSAGE_SYNC_ENABLED=True, SLACK_OWNER_INVENTORY_ENABLED=True,
                   MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID="TMLAI", COMMUNITY_CHAT_SIGNUP_ENABLED=False)
class SlackFileStreamProofTests(_SlackPreviewTestBase):
    def setUp(self):
        super().setUp()
        self.grant = self.member()
        CommunityBridgeChannel.objects.create(audience="community", slack_visibility="public", mirror_decision="mirror",
            slack_workspace_id="TMLAI", slack_channel_id="CRANDOM",
            destination_platform=CommunityBridgePlatform.BUZZ, destination_channel_id="buzz-random")

    def mint(self):
        response = self.client.get(reverse("community_chat_link_preview_file"), {"slack_file": "F0CFW8C6TAR"})
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def slice(self, url, start):
        return APIClient().get(url, HTTP_RANGE=f"bytes={start}-")

    def chunk(self, start):
        return _FakeRangeResponse(body=b"0123456789", headers={"Content-Range": f"bytes {start}-{start + 9}/5000000"})

    @patch(BYTES)
    @patch(SLACK)
    def test_ranges_after_the_play_link_make_no_slack_calls(self, slack, session_get):
        self.provider(slack, {"ok": True, "file": dict(VIDEO_FILE)})
        url = self.mint().data["stream_url"]
        slack_calls = slack.call_count
        self.assertGreater(slack_calls, 0)

        for start in (0, 10, 20):
            session_get.return_value = self.chunk(start)
            response = self.slice(url, start)
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.content, b"0123456789")

        self.assertEqual(slack.call_count, slack_calls)
        self.assertEqual(session_get.call_count, 3)
        self.assertEqual(session_get.call_args.args[0], VIDEO_FILE["mp4"])
        self.assertEqual(session_get.call_args.kwargs["headers"]["Authorization"], "Bearer xoxp-owner")

    @patch(SLACK)
    def test_a_second_play_link_reuses_the_proof(self, slack):
        self.provider(slack, {"ok": True, "file": dict(VIDEO_FILE)})
        first = self.mint()
        calls = slack.call_count
        second = self.mint()

        self.assertEqual(slack.call_count, calls)
        self.assertEqual(second.data["file_kind"], "video")
        self.assertEqual(second.data["duration"], first.data["duration"])

    @patch(BYTES)
    @patch(SLACK)
    def test_proof_never_stores_the_slack_token(self, slack, session_get):
        self.provider(slack, {"ok": True, "file": dict(VIDEO_FILE)})
        self.mint()
        from community_chat.slack_file_streams import _proof_key

        self.assertNotIn("xoxp", str(cache.get(_proof_key(self.user, "F0CFW8C6TAR"))))

    @patch(BYTES)
    @patch(SLACK)
    def test_revoked_grant_stops_playback_at_the_next_range(self, slack, session_get):
        self.provider(slack, {"ok": True, "file": dict(VIDEO_FILE)})
        url = self.mint().data["stream_url"]
        SlackDmMirrorGrant.objects.filter(pk=self.grant.pk).update(revoked_at=timezone.now(), status="revoked")

        response = self.slice(url, 0)

        self.assertEqual(response.status_code, 404)
        session_get.assert_not_called()

    @patch(BYTES)
    @patch(SLACK)
    def test_expired_proof_proves_the_share_again(self, slack, session_get):
        self.provider(slack, {"ok": True, "file": dict(VIDEO_FILE)})
        url = self.mint().data["stream_url"]
        calls = slack.call_count
        from community_chat.slack_file_streams import _proof_key

        cache.delete(_proof_key(self.user, "F0CFW8C6TAR"))
        session_get.return_value = self.chunk(0)
        self.assertEqual(self.slice(url, 0).status_code, 206)
        self.assertGreater(slack.call_count, calls)

    @patch(BYTES)
    @patch(SLACK)
    def test_slack_refusing_the_bytes_drops_the_proof_and_proves_again(self, slack, session_get):
        self.provider(slack, {"ok": True, "file": dict(VIDEO_FILE)})
        url = self.mint().data["stream_url"]
        calls = slack.call_count
        session_get.side_effect = [_Refused(403), self.chunk(0)]

        response = self.slice(url, 0)

        self.assertEqual(response.status_code, 206)
        self.assertGreater(slack.call_count, calls)

    @patch(SLEEP)
    @patch(SLACK)
    def test_a_short_shared_budget_wait_happens_inside_the_request(self, slack, sleep):
        self.provider(slack, {"ok": True, "file": dict(VIDEO_FILE)})
        provide = slack.side_effect
        waits = iter([BudgetDeferred(1)])

        def first_busy(*args, **kwargs):
            for error in waits:
                raise error
            return provide(*args, **kwargs)

        slack.side_effect = first_busy
        self.mint()
        sleep.assert_called_once_with(1)

    @patch(SLEEP)
    @patch(SLACK, side_effect=BudgetDeferred(30))
    def test_a_long_wait_still_answers_503_with_its_retry_after(self, slack, sleep):
        response = self.client.get(reverse("community_chat_link_preview_file"), {"slack_file": "F0CFW8C6TAR"})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "30")
        sleep.assert_not_called()

    @patch(SLEEP)
    @patch(SLACK, side_effect=BudgetDeferred(1))
    def test_the_wait_happens_once_per_request(self, slack, sleep):
        response = self.client.get(reverse("community_chat_link_preview_file"), {"slack_file": "F0CFW8C6TAR"})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(sleep.call_count, 1)
