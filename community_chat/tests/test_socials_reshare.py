"""Exercise the operator command through the real Socials client, entirely offline."""

import json
from copy import deepcopy
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from community_chat import socials
from community_chat.management.commands import reshare_social_linkedin as reshare
from community_chat.tests import test_socials_unit as fixtures
from community_chat.tests_socials_zernio import response
from core.models import User

MEMBER = {"id": "member", "platform": "linkedin", "owner": fixtures.SAM, "profile_id": "personal",
          "username": "person", "label": "Personal", "platform_user_id": "13", "publishers": [fixtures.SAM]}
GRANTS = [MEMBER, fixtures.ACCOUNTS[0]]
WHEN = fixtures.instant()
START = socials._instant(WHEN)


@override_settings(SOCIALS_ENABLED=True, SOCIALS_ACCOUNTS=json.dumps(GRANTS),
                   SOCIALS_ZERNIO_KEYS='{"team":"fake-team","personal":"fake-personal"}')
class LinkedInReshareTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("community_chat.socials_personal._check_reserved"))  # No persisted owners here.
        self.user = User(pk=7, is_active=True, is_superuser=True, community_chat_profile_id=UUID(fixtures.SAM))
        self.lookup = self.enterContext(patch.object(User.objects, "filter"))
        self.lookup.return_value.first.return_value = self.user
        self.now = self.enterContext(patch.object(reshare, "_now", return_value=START - timedelta(hours=1)))
        self.sleep = self.enterContext(patch.object(reshare, "sleep"))
        self.enterContext(patch.object(fixtures, "ACCOUNTS", GRANTS))
        self.provider = fixtures.MockProvider()
        self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", side_effect=self.send))
        grant = socials.destinations_for(self.user)["member"]
        self.original = {
            "id": "source", "profileId": None, "externalId": grant.marker(str(UUID(int=112))), "status": "scheduled",
            "scheduledFor": WHEN, "updatedAt": fixtures.instant(0), "content": "Original caption",
            "mediaItems": [{"type": "video", "url": fixtures.VIDEO}],
            "platforms": [{"id": "leg-source", "platform": "linkedin", "profileId": "personal",
                           "accountId": "member", "status": "pending"}],
        }
        self.provider.posts["source"] = self.original
        self.args = ["--actor-id", "7", "--post-id", "source", "--member-account-id", "member",
                     "--page-account-id", "li", "--scheduled-for", WHEN]
        self.job_state = "succeeded"
        self.restricted_jobs = False
        self.urn = "urn:li:ugcPost:123"
        self.url = fixtures.RESHARE
        self.digest = self.invoke("--dry-run")["digest"]
        self.assertFalse(self.provider.writes)
        self.now.return_value = START

    def invoke(self, *args):
        output = StringIO()
        call_command("reshare_social_linkedin", *self.args, *args, stdout=output)
        return json.loads(output.getvalue())

    def publish(self):
        return self.invoke("--publish", "--digest", self.digest)

    def send(self, request, **kwargs):
        path = urlsplit(request.url).path
        if path.startswith("/v2/jobs/"):
            post_id = path.split("job_post_")[1]
            job = self.provider.posts[post_id]
            if self.job_state == "succeeded":
                job.update(status="published", updatedAt=WHEN)
                job["platforms"][0].update(status="published", publishedAt=WHEN,
                                           platformPostId=self.urn, platformPostUrl=self.url)
            if self.restricted_jobs:
                return response({}, 403)
            return response({"id": "job_post_" + post_id, "type": "post_publish",
                             "status": self.job_state, "result": {"postId": post_id}})
        if request.method == "POST":
            self.assertEqual(request.headers["Authorization"], "Bearer fake-team")
            self.assertEqual(self.original["status"], "published")
            try:
                return self.provider.send(request, **kwargs)
            finally:
                # v2 assigns an immediate post a scheduledFor timestamp.
                self.provider.posts["job-1"]["scheduledFor"] = WHEN
        return self.provider.send(request, **kwargs)

    def test_waits_for_original_and_confirms_one_page_reshare_across_retries(self):
        self.job_state = "running"
        self.sleep.side_effect = lambda _: setattr(self, "job_state", "succeeded")
        self.assertEqual(self.publish(), {"status": "published", "post_id": "job-1"})
        self.sleep.assert_called_once()
        self.assertEqual(self.publish()["post_id"], "job-1")
        self.assertEqual(len(self.provider.writes), 1)
        _, _, body = self.provider.writes[0]
        self.assertTrue(body["publishNow"])
        self.assertNotIn("content", body)
        self.assertNotIn("mediaItems", body)
        self.assertEqual(body["platforms"][0]["platformOptions"],
                         {"organizationUrn": "urn:li:organization:12", "reshareUrl": self.urn})
        self.assertTrue(socials.destinations_for(self.user)["li"].owns(body))

    def test_page_booking_after_dry_run_blocks_an_additional_reshare(self):
        self.provider.posts["later"] = {
            "id": "later", "status": "scheduled", "scheduledFor": WHEN,
            "platforms": [{"platform": "linkedin", "accountId": "li", "status": "pending"}],
        }
        with self.assertRaises(CommandError):
            self.publish()
        self.assertFalse(self.provider.writes)

    def test_recovers_uncertain_create_by_signed_marker_and_strips_tracking(self):
        self.provider.lose_reply = True
        self.urn = "urn:li:activity:123456"
        self.url += "?trackingId=omitted"
        self.assertEqual(self.publish()["status"], "published")
        self.assertEqual(len(self.provider.writes), 1)
        target = self.provider.writes[0][2]["platforms"][0]
        self.assertEqual(target["platformOptions"]["reshareUrl"], fixtures.RESHARE)

    def test_restricted_jobs_key_still_requires_published_readback(self):
        self.restricted_jobs = True
        self.assertEqual(self.publish()["status"], "published")
        self.assertEqual(len(self.provider.writes), 1)

    def test_source_rechecked_after_publication(self):
        self.job_state = "running"

        def change(_):
            self.original["content"] = "Changed in provider"
            self.job_state = "succeeded"

        self.sleep.side_effect = change
        with self.assertRaises(CommandError):
            self.publish()
        self.assertFalse(self.provider.writes)

    def test_published_activity_needs_a_genuine_linkedin_post_link(self):
        self.urn, self.url = "urn:li:activity:123", "https://linkedin.com.example.org/feed/update/urn:li:activity:123"
        with self.assertRaises(CommandError):
            self.publish()
        self.assertFalse(self.provider.writes)

    def test_forged_marker_changed_media_content_schedule_or_removed_job_fails_closed(self):
        for change in ({"visibility": "private"}, {"externalId": "forged"}, {"mediaItems": []}, {"content": "replacement"},
                       {"scheduledFor": fixtures.instant(5)}, {"status": "cancelled"}, {"warnings": ["missing"]}):
            with self.subTest(change=change), self.assertRaises(CommandError):
                self.provider.posts["source"] = {**deepcopy(self.original), **change}
                self.publish()
        self.assertFalse(self.provider.writes)

    def test_missing_access_wrong_default_or_wrong_owner_cannot_publish(self):
        self.provider.wrong_default = True
        with self.assertRaises(CommandError):
            self.publish()
        self.provider.wrong_default = False
        self.user.community_chat_profile_id = UUID(fixtures.EDITOR)
        with self.assertRaises(CommandError):
            self.publish()
        self.assertFalse(self.provider.writes)

    def test_admin_access_rechecked_after_waiting(self):
        self.lookup.return_value.first.side_effect = [self.user, None]
        with self.assertRaises(CommandError):
            self.publish()
        self.assertFalse(self.provider.writes)

    def test_expires_while_waiting_or_before_start(self):
        self.now.return_value = START - timedelta(seconds=1)
        with self.assertRaises(CommandError):
            self.publish()
        self.now.return_value = START
        self.job_state = "running"
        self.sleep.side_effect = lambda _: setattr(self.now, "return_value", START + reshare.WINDOW)
        with self.assertRaises(CommandError):
            self.publish()
        self.assertFalse(self.provider.writes)

    def test_missing_digest_and_failed_source_do_not_publish(self):
        with self.assertRaises(CommandError):
            self.invoke("--publish")
        self.job_state = "failed"
        with self.assertRaises(CommandError):
            self.publish()
        self.assertFalse(self.provider.writes)

    def test_changed_or_duplicate_page_job_never_creates_replacement(self):
        self.publish()
        page = self.provider.posts["job-1"]
        page["content"] = "Unexpected commentary"
        with self.assertRaises(CommandError):
            self.publish()
        self.provider.posts["clone"] = {**page, "id": "clone"}
        with self.assertRaises(CommandError):
            self.publish()
        self.assertEqual(len(self.provider.writes), 1)
