"""MLAI Wrapped made by media-intel, end to end through the member and admin endpoints.

media-intel is ``FakeMediaIntel``, a labelled stand-in for its show tools; no
test reaches a real media-intel. Storage is the in-memory ``FakeBucket``: a
finished show's files stay in media-intel, so new requests never write to it.
"""

import io
import json
import time
import uuid
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from community_chat import media_intel_shows as mi
from community_chat import wrapped_attendance, wrapped_capture
from community_chat.account_sessions import issue_account_session
from crm.models import CrmEvent, EventRegistration
from community_chat import wrapped, wrapped_media_intel as maker, wrapped_storage, wrapped_views as views
from community_chat.onboarding_models import CommunityMemberConsent, CommunityMemberProfile
from community_chat.wrapped_models import (
    MEDIA_INTEL, PEOPLE, WrappedCleanup, WrappedEvent, WrappedRequest, show_cleanup, shows_cleanup,
)
from core.models import User, UserEmailAlias
from roo.models import PointsAdmin

from .wrapped_fixtures import (
    ASSETS, MI_FILES, MI_SETTINGS, MP4, PERSON_A, PERSON_B, FakeBucket, FakeMediaIntel, Refused, photo, poster,
    show_route_start,
)

STATS = {"year": 2026, "as_of": "2026-12-23T01:00:00+00:00",
         "columns": {"Roo points earned": "120", "Level": "7", "Rank": "Prompt Heckler"}}
BADGES = [{"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"}]
State = WrappedRequest.State
# The photo start of today's release; the tests below otherwise start shows the way the retired route did.
PHOTO_START = wrapped.start
CUT = "dddddddd-0000-4000-8000-000000000001"


@override_settings(
    COMMUNITY_CHAT_WRAPPED_ENABLED=True, COMMUNITY_CHAT_WRAPPED_AUDIENCE="allowlist",
    COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL="CWRAPPED", COMMUNITY_CHAT_WRAPPED_YEAR=2026,
    COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="wrapped.example.test", COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test",
    **MI_SETTINGS,
)
class WrappedMediaIntelTests(TestCase):
    def setUp(self):
        cache.clear()
        self.enterContext(patch("community_chat.wrapped_capture.enabled", return_value=True))
        self.real_events = wrapped_attendance.year_events
        self.events = self.enterContext(patch.object(
            wrapped_attendance, "year_events", return_value={("hack night", "2026-03")}))
        self.ada = User.objects.create(email="ada@example.test", first_name="Augusta", last_name="King")
        CommunityMemberProfile.objects.create(user=self.ada, first_name="Ada", last_name="Lovelace", status="approved")
        self.operator = User.objects.create(email="op@example.test", first_name="Olive", slack_id="UOP")
        PointsAdmin.objects.create(slack_user_id="UOP", user=self.operator, role="admin")
        self.enterContext(self.settings(COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS=str(self.ada.pk)))
        self.bucket = FakeBucket()
        self.legacy = FakeBucket()
        self.legacy.name = "default.test"
        self.legacy.client = SimpleNamespace(bucket=lambda name: self.bucket)
        self.enterContext(patch.object(wrapped_storage, "get_storage_bucket", return_value=self.legacy))
        self.enterContext(patch.object(wrapped, "member_snapshot", return_value=(STATS, BADGES)))
        self.slack = self.enterContext(
            patch("integrations.services.slack.SlackService.send_message", return_value=(True, "1.2")))
        self.enterContext(patch("community_chat.admin_views.is_mlai_admin_request", return_value=True))
        self.mi = FakeMediaIntel()
        for patcher in self.mi.patches(mi):
            self.enterContext(patcher)
        # These tests cover shows started before the people route (#1746): start them the way that release did.
        self.enterContext(patch.object(wrapped, "start", show_route_start))

    @override_settings(DEFAULT_BACKEND_URL="https://api.example.test")
    def test_account_bound_capture_through_review_with_real_event_and_no_check_in(self):
        self.events.side_effect = self.real_events
        device = SimpleNamespace(client_id="mlai-chat-ios", installation_id=uuid.uuid4(),
                                 origin="mlaichat://callback", platform="ios", device_name="Test phone",
                                 public_key="a" * 64)
        credentials = issue_account_session(self.ada, device)
        member = APIClient()
        member.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials.access_token}")
        base = "/api/v1/community-chat/wrapped/"
        choices = {"consent_version": wrapped.CONSENT_VERSION}
        moment = datetime(2026, 3, 9, tzinfo=tz.utc)
        CrmEvent.objects.create(name="Hack Night", luma_event_id="evt-test", start_at=moment)
        # No registration or check-in: every matched photo from a year's MLAI event is used.
        self.assertFalse(EventRegistration.objects.exists())
        grant = member.post(base + "capture/", choices, format="json")
        self.assertEqual(grant.status_code, 201, grant.data)
        ticket = grant.data["url"].split("#")[1]

        def step(**fields):
            return self.client.post(base + "camera/step/", {"ticket": ticket, **fields},
                                    content_type="application/json", HTTP_ORIGIN="https://api.example.test")

        self.assertFalse(CommunityMemberConsent.objects.exists())
        self.assertFalse(WrappedRequest.objects.exists())
        challenge = step().json()
        cache.set(wrapped_capture._key(ticket) + ":prompt", time.time() - 3, 60)
        final = {"consent": True, "proof": challenge["proof"], "frames": ["mock"] * (3 + 2 * challenge["blinks"])}
        with patch.object(wrapped_capture, "_verify", return_value=SimpleUploadedFile("live.jpg", photo(), "image/jpeg")):
            self.assertEqual(step(**final).status_code, 200)
            self.assertEqual(step(**final).status_code, 400)
        self.assertFalse(wrapped.admin_request(self.row())["selfie"]["available"])
        self.assertEqual(self.mi.queries, {})
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.assertFalse(self.bucket.counter)
        self.assertIsNone(self.row().selfie)
        status = member.get(base).data
        self.assertEqual(status["state"], "queued")
        self.assertIsNone(status["confirm_step"])
        self.assertFalse(status["photos"] or status["candidates"] or status["share"]["public"])
        self.assertEqual(member.get(base + "photos/1/").status_code, 404)
        self.assertEqual(member.post(base + "confirm/", {"make": True}, format="json").status_code, 410)
        self.assertEqual(sum(bool(args.get("start")) for _, args in self.mi.calls), 1)
        self.assertTrue(CommunityMemberConsent.objects.filter(
            user=self.ada, purpose=wrapped.PHOTO_MATCH, policy_version="wrapped-au-3", granted=True).exists())
        self.mi.advance(str(self.row().show_id), "ready")
        self.due()
        wrapped.tick()
        self.assertEqual(member.get(base).data["state"], "ready")

    def test_lost_match_answer_recovers_without_a_second_camera_or_person_selection(self):
        self.mi.lose_answer = {"confirm_wrapped_show"}
        self.assertEqual(self.start().data["state"], "matching")
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        self.assertEqual(self.status()["state"], "queued")
        self.assertEqual(self.row().show["approved"], [{"event": "hack night", "date": "2026-03"}])
        self.assertEqual(sum("person_ids" in args for _, args in self.mi.calls), 1)

    def test_lost_render_reply_is_reconciled_without_starting_again(self):
        real = self.mi.tool_confirm_wrapped_show

        def lose_start(**arguments):
            if arguments.get("start"):
                self.mi.lose_answer = {"confirm_wrapped_show"}
            return real(**arguments)

        with patch.object(self.mi, "tool_confirm_wrapped_show", side_effect=lose_start):
            self.assertEqual(self.start().data["state"], "matching")
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        self.assertEqual(self.status()["state"], "queued")
        self.assertEqual(sum(bool(args.get("start")) for _, args in self.mi.calls), 1)
        self.assertNotIn(PERSON_A, json.dumps(self.row().show))

    # ------------------------------------------------------------ helpers

    def call(self, view, method, user, data=None, format="json", **kwargs):
        request = getattr(APIRequestFactory(), method)("/x/", data, format=format)
        force_authenticate(request, user=user)
        request.community_chat_client_id = "mlai-chat-desktop"
        request.community_chat_platform = "macos"
        response = view.as_view(throttle_classes=[])(request, **kwargs)
        if hasattr(response, "render"):
            response.render()
        return response

    def start(self):
        from rest_framework.response import Response

        with patch.object(wrapped_capture, "authorise_commit"):
            try:
                row = wrapped.start(
                    self.ada, capture=None, photo=SimpleUploadedFile("live.jpg", photo(), "image/jpeg"),
                    consent_version=wrapped.CONSENT_VERSION, photo_match=True, platform="macos",
                )
            except wrapped.WrappedError as error:
                return views._answer(error)
        row.refresh_from_db()
        return Response(wrapped.status(self.ada, row), status=201)

    def confirm(self, **body):
        body.setdefault("include_photos", [a for a in ASSETS if a not in body.get("exclude_photos", [])])
        return self.call(views.WrappedConfirmView, "post", self.ada, body)

    def status(self):
        return self.call(views.WrappedView, "get", self.ada).data

    def row(self):
        return wrapped.current(self.ada)

    def show(self):
        return self.mi.shows[str(self.row().show_id)]

    def tools(self):
        return [name for name, _ in self.mi.calls]

    def due(self):
        WrappedRequest.objects.update(sync_after=timezone.now())

    def to_queue(self):
        response = self.start()
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def made(self, **show):
        self.to_queue()
        self.mi.advance(str(self.row().show_id), "ready", **show)
        self.due()
        return wrapped.tick()

    def follow(self, url):
        """Follow a member's media link as their app would, from the backend's own origin."""
        prefix = "https://api.example.test"
        self.assertTrue(url.startswith(prefix + "/wrapped/media/"), url)
        return self.client.get(url.removeprefix(prefix))

    # ------------------------------------------------------------ the flag

    def test_no_operator_fallback_when_the_flag_is_off(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False):
            self.assertEqual(self.start().status_code, 404)
        self.assertIsNone(self.row())
        self.assertFalse(self.bucket.counter)
        self.assertEqual(self.mi.calls, [])

    def test_no_bucket_is_needed_from_the_camera_to_the_finished_video(self):
        no_bucket = AssertionError("no Google storage for a media-intel video")
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET=""), \
                patch.object(wrapped_storage, "get_storage_bucket", side_effect=no_bucket):
            self.made()
            status = self.status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(self.follow(status["video"]["url"]).status_code, 302)
        self.assertEqual((self.bucket.counter, self.legacy.counter), (0, 0))

    def test_an_earlier_copy_never_reaches_the_default_bucket(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET=self.legacy.name), self.assertRaises(OSError):
            wrapped_storage._bucket(f"wrapped/au/{self.legacy.name}/x/show/a/video.mp4")
        self.assertFalse(self.legacy.counter)

    def test_the_camera_image_never_enters_storage_or_a_worker_queue(self):
        response = self.start()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.tools(), ["find_person_by_photo", "start_wrapped_show", "confirm_wrapped_show",
                                        "get_wrapped_show", "confirm_wrapped_show"])
        start = self.mi.calls[1][1]
        self.assertEqual((start["display_name"], start["photo_consent"], start["external_ref"], start["year"]),
                         ("Ada Lovelace", False, str(self.row().pk), 2026))
        self.assertEqual(start["level_up"], {"level": "7", "rank": "Prompt Heckler"})
        self.assertEqual(start["stats"], [{"key": "Roo points earned", "label": "Roo points earned", "value": "120"}])
        self.assertNotIn("ada@example.test", json.dumps(self.mi.calls))
        self.assertEqual(self.bucket.counter, 0, "no persistent portrait, even temporarily")
        row = self.row()
        self.assertEqual((row.maker, row.state, row.selfie, row.alert_due), (MEDIA_INTEL, "queued", None, ""))
        self.slack.assert_not_called()
        status = response.data
        self.assertEqual((status["state"], status["confirm_step"], status["working"]), ("queued", None, True))
        self.assertEqual(status["candidates"], [])
        self.assertEqual(self.show()["people"], [PERSON_A])
        self.assertNotIn(PERSON_B, json.dumps(status, default=str))
        self.assertNotIn(PERSON_A, json.dumps(row.show))
        self.assertNotIn(PERSON_B, json.dumps(row.show))
        self.assertNotIn("Sam", json.dumps(status, default=str))
        kinds = list(row.events.order_by("pk").values_list("kind", flat=True))
        self.assertEqual(kinds[:2], ["started", "disposal_acknowledged"])
        self.assertTrue(status["seasonal"])
        with self.settings(COMMUNITY_CHAT_WRAPPED_ENABLED=False):
            self.assertFalse(self.status()["seasonal"])
        self.assertFalse(self.row().character)
        self.assertFalse(CommunityMemberConsent.objects.filter(purpose=wrapped.PIXEL_CHARACTER, granted=True).exists())

    def test_a_successful_match_automatically_makes_a_private_video(self):
        queued = self.to_queue()
        self.assertEqual((queued["state"], queued["working"], queued["queue"]["position"]), ("queued", True, 2))
        self.assertFalse(queued["photos"] or queued["share"]["public"])
        self.assertEqual(self.show()["removed"], [])
        self.assertEqual(self.show()["plan"], ASSETS)
        self.assertEqual(self.mi.calls[-1][1].get("stock_character"), True)
        self.assertNotIn(ASSETS[0], json.dumps(self.row().show))
        show_id = str(self.row().show_id)
        self.mi.advance(show_id, "making", stage="rendering")
        self.due()
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        self.assertEqual((self.status()["state"], self.status()["progress_label"]), ("making", "Making your video…"))
        self.mi.advance(show_id, "ready")
        self.due()
        wrapped.tick()
        ready = self.status()
        self.assertEqual(ready["state"], "ready")
        self.assertFalse(ready["share"]["public"])
        video = ready["video"]
        self.assertEqual(video["download_url"], video["url"])
        self.assertEqual((video["size_bytes"], video["filename"]), (len(MP4), "mlai-wrapped-2026.mp4"))
        self.assertEqual(self.bucket.names(), [], "media-intel keeps the files; nothing is copied")
        self.assertEqual(self.mi.reads, [(f"show-{show_id}.mp4", "range"), (f"show-{show_id}.jpg", "whole")])
        self.assertIn(show_id, self.mi.shows, "the show stays in media-intel as the member's video")
        row = self.row()
        self.assertEqual(str(row.show_id), show_id)
        self.assertEqual((row.poster["width"], row.poster["height"]), (1200, 630))
        self.assertNotIn(MI_FILES, json.dumps([row.video, row.poster, row.show]))
        self.assertEqual((row.sync_after, WrappedCleanup.objects.count()), (None, 0))
        followed = self.follow(video["url"])
        self.assertEqual(followed.status_code, 302)
        self.assertTrue(followed["Location"].startswith(f"{MI_FILES}/show-{show_id}.mp4?"))
        self.assertEqual(followed["Cache-Control"], "no-store")
        cover = self.follow(video["poster_url"])
        self.assertTrue(cover["Location"].startswith(f"{MI_FILES}/show-{show_id}.jpg?"))
        self.assertEqual(self.call(views.WrappedShareView, "post", self.ada, {"public": True}).status_code, 200)

    def test_shared_cover_is_branded_and_revocable_without_exposing_event_stills(self):
        self.made()
        self.assertFalse(self.row().share_code)
        self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        base = f"/wrapped/{self.row().share_code}"
        page = self.client.get(base)
        self.assertContains(page, "Ada&#x27;s MLAI Wrapped 2026")
        self.assertNotContains(page, "Lovelace")
        with patch.object(wrapped, "poster_bytes", side_effect=AssertionError("no member still")):
            poster = self.client.get(base + "/poster.jpg")
        self.assertEqual(poster.status_code, 200)
        self.assertEqual(poster["Cache-Control"], "no-store")
        self.assertEqual(maker._size(poster.content), {"width": 1200, "height": 630})
        self.assertEqual(self.bucket.names(), [])
        self.call(views.WrappedShareView, "post", self.ada, {"public": False})
        self.assertEqual(self.client.get(base + "/poster.jpg").status_code, 404)

    def test_the_show_stays_in_media_intel_until_the_member_deletes_it(self):
        self.made()
        show_id = str(self.row().show_id)
        self.assertEqual(list(self.mi.shows), [show_id])
        self.assertFalse(self.row().events.filter(kind="show_withdrawn").exists())
        self.assertTrue(self.status()["seasonal"])
        self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        links = self.status()["video"]
        self.call(views.WrappedView, "delete", self.ada)
        self.assertFalse(self.row().video or self.row().poster or self.row().share_code or self.row().show)
        self.assertEqual((self.mi.shows, self.bucket.names()), ({}, []))
        for url in (links["url"], links["poster_url"]):
            self.assertEqual(self.follow(url).status_code, 404, "a member link dies with the request")

    def test_member_links_lead_to_a_fresh_media_intel_link_for_fifteen_minutes(self):
        self.made()
        links = self.status()["video"]
        reads = self.tools().count("get_wrapped_show")
        first = self.follow(links["url"])["Location"]
        self.assertEqual(self.follow(links["url"])["Location"], first, "one link is handed out again briefly")
        self.assertEqual(self.tools().count("get_wrapped_show"), reads + 1)
        cache.clear()
        self.mi.now += 30
        self.assertNotEqual(self.follow(links["url"])["Location"], first, "never a stored link")
        token = links["url"].split("/media/")[1].split("/")[0]
        self.assertEqual(self.client.get(f"/wrapped/media/{token}/poster.jpg").status_code, 404, "one file a link")
        self.assertEqual(self.client.get(f"/wrapped/media/{token[:-2]}xx/video.mp4").status_code, 404)
        later = timezone.now() + wrapped.MEDIA_LINK + timedelta(seconds=5)
        with patch("django.core.signing.time", SimpleNamespace(time=lambda: later.timestamp())):
            self.assertEqual(self.follow(links["url"]).status_code, 404)

    def test_media_intel_unavailable_asks_the_member_to_try_again(self):
        self.made()
        links = self.status()["video"]
        self.mi.down = True
        answer = self.follow(links["url"])
        self.assertEqual((answer.status_code, answer["Retry-After"]), (503, "30"))
        self.mi.down = False
        self.assertEqual(self.row().state, "ready")
        self.assertEqual(self.follow(links["url"]).status_code, 302)

    def test_a_ready_show_withdrawn_in_media_intel_fails_the_request(self):
        self.made()
        self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        code, links = self.row().share_code, self.status()["video"]
        del self.mi.shows[str(self.row().show_id)]
        self.assertEqual(self.follow(links["url"]).status_code, 404)
        row = self.row()
        self.assertEqual((row.state, row.failure_code, row.show_id), ("failed", "could_not_make", None))
        self.assertFalse(row.video or row.poster or row.share_code)
        self.assertEqual(self.client.get(f"/wrapped/{code}/video.mp4").status_code, 404)
        self.assertEqual(self.start().data["state"], "queued", "the member can make another")

    def test_a_media_link_from_another_show_is_never_followed(self):
        self.made()
        links = self.status()["video"]
        foreign = {**self.mi.view(str(self.row().show_id)), "show_id": PERSON_B}
        with patch.object(mi, "get_show", return_value=foreign):
            self.assertEqual(self.follow(links["url"]).status_code, 404)

    def test_the_share_page_plays_media_intels_copy(self):
        self.made()
        self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        base = f"/wrapped/{self.row().share_code}"
        page = self.client.get(base)
        self.assertIn(MI_FILES, page["Content-Security-Policy"].split("media-src")[1])
        video = self.client.get(base + "/video.mp4")
        self.assertEqual(video.status_code, 302)
        self.assertTrue(video["Location"].startswith(f"{MI_FILES}/show-{self.row().show_id}.mp4?"))
        self.assertIn(MI_FILES, video["Content-Security-Policy"])
        self.mi.down = True
        cache.clear()
        self.assertEqual(self.client.get(base + "/video.mp4").status_code, 503)

    def test_without_the_character_consent_nothing_is_spent(self):
        self.to_queue()
        self.assertFalse(any("max_cost_usd" in args for _, args in self.mi.calls))
        self.assertEqual(self.show()["character"], "stock")

    def test_retired_gallery_cannot_be_used_to_expose_or_change_the_video(self):
        self.to_queue()
        before = self.tools()
        for body in ({"people": []}, {"people": [PERSON_A], "make": True}, {"exclude_photos": ASSETS}):
            self.assertEqual(self.confirm(**body).status_code, 410)
        self.assertEqual(self.call(views.WrappedPhotoView, "get", self.ada, number=1).status_code, 404)
        self.assertEqual(before, self.tools())

    def test_a_changed_plan_is_never_automatically_accepted(self):
        real = self.mi.tool_confirm_wrapped_show

        def changed(**arguments):
            view = real(**{**arguments, "start": False})
            return {**view, "queued": False} if arguments.get("start") else view

        with patch.object(self.mi, "tool_confirm_wrapped_show", side_effect=changed):
            status = self.start().data
        self.assertEqual(status["state"], "failed")
        self.assertIsNone(status["confirm_step"])
        self.assertFalse(self.mi.shows or status["photos"])

    # ------------------------------------------------------------ another photo, owners

    def test_an_unusable_photo_asks_for_another_on_the_same_show(self):
        self.mi.outcome = "needs_photo"
        first = self.start().data
        self.assertEqual((first["state"], first["failure"]["code"]), ("needs_photo", "photo_unusable"))
        self.assertIn("face", first["failure"]["message"])
        show_id = self.row().show_id
        self.mi.outcome = "confirm"
        later = timezone.now() + timedelta(hours=3)
        with patch("django.utils.timezone.now", return_value=later):
            second = self.start().data
        self.assertEqual(second["state"], "queued")
        self.assertEqual((self.row().show_id, self.row().attempts), (show_id, 2))
        again = [args for name, args in self.mi.calls if name == "start_wrapped_show"][-1]
        self.assertEqual(set(again), {"show_id", "query_id"})
        self.assertIsNone(self.row().selfie_expires_at)
        self.assertEqual(self.bucket.counter, 0)

    def test_a_weak_match_waits_for_an_owner_and_takes_a_clearer_photo(self):
        self.mi.outcome = "weak"
        status = self.start().data
        self.assertEqual((status["state"], status["failure"]["code"], status["working"]),
                         ("needs_attention", "weak_match", True))
        self.slack.assert_not_called()
        self.mi.outcome = "confirm"
        self.assertEqual(self.start().data["state"], "queued")

    def test_an_owner_letting_the_show_go_on_reaches_the_member(self):
        self.mi.outcome = "weak"
        self.start()
        self.mi.advance(str(self.row().show_id), "needs_admin", reason="claimed")
        self.due()
        wrapped.tick()
        self.assertEqual(self.status()["failure"]["code"], "claimed")
        self.assertEqual(self.start().status_code, 409, "a claim is for an owner, not another photo")
        self.mi.advance(str(self.row().show_id), "confirm")
        self.due()
        wrapped.tick()
        self.assertEqual(self.status()["state"], "queued")

    # ------------------------------------------------------------ media-intel down or refusing

    def test_unavailable_matcher_does_not_store_or_retry_a_portrait(self):
        self.mi.down = True
        self.assertEqual(self.start().status_code, 503)
        self.assertIsNone(self.row())
        self.mi.down = False
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.assertEqual(self.bucket.counter, 0)
        self.assertFalse(self.mi.calls)
        self.assertEqual(self.start().data["state"], "queued")

    def test_a_refused_start_clears_the_match_and_requires_a_new_check(self):
        self.mi.outcome = "refuse"
        self.assertEqual(self.start().data["state"], "failed")
        self.assertFalse(self.row().selfie or self.row().show or self.row().show_id)
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.assertEqual(self.mi.queries, {})
        self.mi.outcome = "confirm"
        self.assertEqual(self.start().data["state"], "queued")

    def test_unavailable_replacement_keeps_no_private_camera_data(self):
        self.mi.outcome = "needs_photo"
        self.start()
        self.mi.down = True
        self.assertEqual(self.start().status_code, 503)
        self.assertEqual(self.row().state, "needs_photo")
        self.assertIsNone(self.row().selfie)
        self.assertFalse(self.bucket.counter)
        self.assertEqual(wrapped.tick()["photos_sent"], 0)

    def test_a_show_in_a_state_we_do_not_know_is_kept_and_read_again(self):
        real = self.mi.tool_start_wrapped_show

        def searching(**arguments):
            view = real(**arguments)
            self.mi.advance(view["show_id"], "searching")
            return {**view, "state": "searching"}

        with patch.object(self.mi, "tool_start_wrapped_show", side_effect=searching):
            status = self.start().data
        row = self.row()
        self.assertEqual((status["state"], status["working"]), ("matching", True))
        self.assertIn(str(row.show_id), self.mi.shows)
        self.assertEqual((row.selfie, self.bucket.names()), (None, []))
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.assertEqual(self.tools().count("start_wrapped_show"), 1, "no second show for the same photo")
        self.mi.advance(str(row.show_id), "confirm")
        self.due()
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        self.assertEqual((self.status()["state"], self.row().show_id), ("queued", row.show_id))

    def test_a_show_that_breaks_the_worker_does_not_stop_the_rest_of_the_pass(self):
        self.to_queue()
        WrappedCleanup.objects.create(prefix="wrapped/elsewhere/", due=timezone.now())
        self.due()
        with patch.object(self.mi, "tool_get_wrapped_show", side_effect=RuntimeError("bad answer")):
            result = wrapped.tick()
        self.assertEqual((result["shows_read"], result["prefixes_cleaned"]), (0, 1))
        self.assertEqual(WrappedCleanup.objects.count(), 0)
        self.assertGreater(self.row().sync_after, timezone.now(), "a show that breaks waits its turn")

    def test_provider_text_is_not_logged_or_saved_as_a_reason(self):
        self.to_queue()
        secret = "private signed URL or member name"
        show_id = str(self.row().show_id)
        self.mi.advance(show_id, secret)
        self.due()
        with self.assertLogs(maker.logger, level="WARNING") as captured:
            wrapped.tick()
        self.assertNotIn(secret, "".join(captured.output))
        self.mi.advance(show_id, "needs_admin", reason=secret)
        self.due()
        wrapped.tick()
        row = self.row()
        self.assertEqual(row.show["reason"], "")
        self.assertNotIn(secret, json.dumps(list(row.events.values_list("detail", flat=True))))

    def test_a_start_answer_that_cannot_be_read_keeps_the_show(self):
        real = self.mi.tool_start_wrapped_show

        def malformed(**arguments):
            view = real(**arguments)
            return {**view, "candidates": [{"person_id": PERSON_A, "faces": 7}]}

        with patch.object(self.mi, "tool_start_wrapped_show", side_effect=malformed):
            self.start()
        row = self.row()
        self.assertIn(str(row.show_id), self.mi.shows)
        self.assertEqual((row.state, row.selfie), ("needs_attention", None))
        self.due()
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        self.assertEqual(self.tools().count("start_wrapped_show"), 1, "no second show for the same photo")
        self.assertEqual((self.status()["state"], self.row().show_id), ("queued", row.show_id))

    def test_no_second_start_after_a_show_reverts_to_review(self):
        self.to_queue()
        self.mi.advance(str(self.row().show_id), "review")
        self.due()
        wrapped.tick()
        self.assertEqual(self.row().state, "failed")
        self.assertEqual(sum(bool(args.get("start")) for _, args in self.mi.calls), 1)
        self.assertFalse(self.mi.shows)

    def test_a_show_withdrawn_in_media_intel_fails_the_request(self):
        self.to_queue()
        del self.mi.shows[str(self.row().show_id)]
        self.due()
        wrapped.tick()
        row = self.row()
        self.assertEqual((row.state, row.show_id, row.failure_code), ("failed", None, "could_not_make"))

    def test_a_failed_show_is_withdrawn_and_a_new_start_makes_a_new_one(self):
        self.to_queue()
        first = str(self.row().show_id)
        self.mi.advance(first, "failed", reason="render_failed")
        self.due()
        wrapped.tick()
        self.assertEqual(self.status()["state"], "failed")
        self.assertNotIn(first, self.mi.shows)
        self.assertEqual(self.start().data["state"], "queued")
        self.assertNotEqual(str(self.row().show_id), first)

    def test_files_that_are_not_a_video_fail_the_request(self):
        for files in ({"video": b"<html>error page</html>"}, {"poster": b"<html>error page</html>"}):
            with self.subTest(files=list(files)):
                self.made(**files)
                row = self.row()
                self.assertEqual((row.state, row.video, row.show_id), ("failed", None, None))
                self.assertEqual((self.mi.shows, self.bucket.names()), ({}, []))

    def test_an_oversized_video_fails_the_request_without_reading_it(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        self.mi.advance(show_id, "ready")
        ready = {**self.mi.view(show_id), "video_bytes": wrapped.MAX_VIDEO_BYTES + 1}
        self.due()
        with patch.object(mi, "get_show", return_value=ready):
            wrapped.tick()
        self.assertEqual((self.row().state, self.mi.reads), ("failed", []))

    def test_a_served_video_bigger_than_the_show_says_fails_the_request(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        self.mi.advance(show_id, "ready")
        self.mi.served_sizes[f"show-{show_id}.mp4"] = wrapped.MAX_VIDEO_BYTES + 1
        self.due()
        wrapped.tick()
        row = self.row()
        self.assertEqual((row.state, row.video, row.show_id), ("failed", None, None))
        self.assertEqual(self.mi.reads, [(f"show-{show_id}.mp4", "range")], "never the whole video")
        self.assertNotIn(show_id, self.mi.shows)

    def test_first_response_with_a_different_reference_never_claims_or_withdraws_that_show_id(self):
        start = self.mi.tool_start_wrapped_show

        def foreign_reply(**arguments):
            return {**start(**arguments), "external_ref": str(uuid.uuid4()), "show_id": PERSON_B}

        with patch.object(self.mi, "tool_start_wrapped_show", side_effect=foreign_reply):
            self.assertEqual(self.start().data["state"], "failed")
        self.assertNotIn("confirm_wrapped_show", self.tools())
        self.assertEqual(self.mi.calls[-1], ("withdraw_wrapped_show", {"external_ref": str(self.row().pk)}))
        self.assertFalse(self.mi.shows)

    def test_changed_consent_or_personalised_character_stops_the_render(self):
        confirm = self.mi.tool_confirm_wrapped_show
        for unexpected in ({"photo_consent": True}, {"character": {"source": "drawn"}}):
            with self.subTest(unexpected=unexpected), patch.object(
                self.mi, "tool_confirm_wrapped_show", side_effect=lambda **args: {**confirm(**args), **unexpected},
            ):
                self.assertEqual(self.start().data["state"], "failed")
                self.assertFalse(any(args.get("start") for _, args in self.mi.calls))
                self.assertFalse(self.mi.shows)

    def test_the_delivery_read_must_come_from_the_expected_show(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        self.mi.advance(show_id, "ready")
        ready = self.mi.view(show_id)
        self.due()
        with patch.object(mi, "get_show", side_effect=[ready, {**ready, "show_id": PERSON_B}]):
            wrapped.tick()
        self.assertEqual(self.mi.reads, [], "no file of another show is read")
        self.assertEqual(self.row().state, "failed")
        self.assertFalse(self.mi.shows or self.bucket.names())
        self.assertFalse(self.row().events.filter(kind="video_ready").exists())

    def test_event_list_change_while_the_files_are_checked_does_not_stop_delivery(self):
        check = maker._checked_files

        def change_after_check(view):
            files = check(view)
            self.events.return_value = set()
            return files

        with patch.object(maker, "_checked_files", side_effect=change_after_check):
            self.made()
        self.assertEqual(self.row().state, "ready")
        self.assertEqual(self.row().events.filter(kind="video_ready").count(), 1)

    def test_media_intel_unavailable_while_the_files_are_checked_is_retried(self):
        with patch.object(mi, "download", side_effect=mi.ShowError("unavailable", transient=True)):
            self.made()
        self.assertEqual(self.row().state, "making")
        self.due()
        wrapped.tick()
        self.assertEqual(self.row().state, "ready")
        self.assertEqual(self.row().events.filter(kind="video_ready").count(), 1)

    # ------------------------------------------------------------ withdrawal and deletion

    # ------------------------------------------- the tagged person, on opening Wrapped

    def failed_show(self):
        """The member's request as the retired show route left it: failed, its show withdrawn."""
        self.to_queue()
        self.mi.advance(str(self.row().show_id), "failed")
        self.due()
        wrapped.tick()
        row = self.row()
        self.assertEqual((row.state, row.maker, row.failure_code), (State.FAILED, MEDIA_INTEL, "could_not_make"))
        self.mi.calls.clear()
        cache.clear()
        return row

    def test_a_tagged_member_whose_show_failed_sees_their_wrapped_on_opening_it(self):
        row = self.failed_show()
        consents = list(CommunityMemberConsent.objects.values_list("pk", flat=True))
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        status = self.status()
        self.assertEqual(status["state"], "ready", status)
        self.assertTrue(status["video"]["url"])
        self.assertIsNone(status["failure"])
        again = self.row()
        self.assertEqual((again.pk, again.maker, again.show_id, again.show["person_id"], again.show["linked_by"]),
                         (row.pk, PEOPLE, uuid.UUID(CUT), PERSON_A, "name"))
        self.assertEqual(again.consent_version, wrapped.CONSENT_VERSION)
        # The consent they gave is kept: nothing new was asked or recorded, and no photo was taken.
        self.assertEqual(list(CommunityMemberConsent.objects.values_list("pk", flat=True)), consents)
        self.assertEqual(self.tools(), ["list_people", "list_wrapped", "start_render", "get_render", "get_render"])
        self.assertTrue(WrappedEvent.objects.filter(request=again, kind="auto_started",
                                                    detail__previous=State.FAILED).exists())
        # Once it is made, reading the status asks media-intel nothing.
        self.mi.calls.clear()
        self.assertEqual(self.status()["state"], "ready")
        self.assertEqual(self.mi.calls, [])

    def people_failed(self):
        """The member's people-route video, failed because its download host was not allowed."""
        self.failed_show()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        with patch.object(mi, "checked_link", side_effect=mi.ShowError("unapproved_destination", transient=False)):
            status = self.status()
        self.assertEqual((status["state"], status["failure"]["code"]), ("failed", "could_not_make"))
        self.assertEqual(self.row().maker, PEOPLE)
        self.assertNotIn("read_retries", self.row().show)
        self.mi.calls.clear()
        cache.clear()

    # ------------------------------------------- deleting a Wrapped made from the tagged person

    def people_ready(self, **show):
        """The member's Wrapped, ready from their tagged person's cut; ``show`` overrides how it was linked."""
        self.failed_show()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        self.assertEqual(self.status()["state"], "ready")
        row = self.row()
        if show:
            row.show = {**row.show, **show}
            row.save(update_fields=["show"])
        self.mi.calls.clear()
        return row

    def withdraw(self):
        """The member deletes their Wrapped; what is due once it commits runs."""
        with self.captureOnCommitCallbacks(execute=True):
            return self.call(views.WrappedView, "delete", self.ada)

    def deleted(self):
        return [arguments for tool, arguments in self.mi.calls if tool == "delete_wrapped"]

    def test_deleting_a_wrapped_found_already_made_deletes_it_in_media_intel_and_keeps_the_name(self):
        row = self.people_ready()
        wrapped_id = row.show["wrapped_id"]
        self.assertEqual(self.withdraw().data["state"], "withdrawn")
        # The cut, its render and what it made go; the operator's name for the person stays.
        self.assertEqual(self.deleted(), [{"wrapped_id": wrapped_id}])
        self.assertEqual((self.mi.wrapped, self.mi.renders), ([], {}))
        self.assertEqual(self.mi.people, [{"person_id": PERSON_A, "name": "Ada Lovelace", "named": True}])
        self.assertFalse(WrappedCleanup.objects.exists())
        event = WrappedEvent.objects.get(request=row, kind="wrapped_to_delete")
        self.assertEqual(event.detail, {"wrapped_id": wrapped_id, "cut_id": CUT, "made_here": False,
                                        "clears_name": False, "reason": "withdrawn"})

    def test_deleting_a_wrapped_its_photo_match_named_clears_that_name(self):
        written = {"person_id": PERSON_A, "name": "Ada Lovelace"}
        self.people_ready(linked_by="photo", made_here=True, tagged=written)
        self.withdraw()
        self.assertEqual(self.deleted()[0]["clear_name"], written)
        self.assertEqual(self.mi.people[0]["named"], False)
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_a_name_renamed_since_the_photo_match_is_left(self):
        self.people_ready(linked_by="photo", made_here=True, tagged={"person_id": PERSON_A, "name": "Ada Lovelace"})
        self.mi.people[0]["name"] = "Ada King"
        self.withdraw()
        self.assertEqual(self.mi.people[0], {"person_id": PERSON_A, "name": "Ada King", "named": True})
        self.assertEqual(self.mi.wrapped, [])
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_a_deletion_media_intel_misses_is_retried_and_reported_until_it_confirms(self):
        row = self.people_ready()
        self.mi.down = True
        self.withdraw()
        self.assertEqual(len(self.mi.wrapped), 1)
        [pending] = wrapped.people.deletions()
        self.assertEqual((pending["wrapped_id"], pending["state"]), (row.show["wrapped_id"], "failed"))
        self.assertEqual(wrapped.worker_status()["wrapped_to_delete"], 1)
        self.mi.down = False
        report = io.StringIO()
        call_command("wrapped_people_report", stdout=report)
        self.assertEqual([entry["state"] for entry in json.loads(report.getvalue())["wrapped_to_delete"]], ["failed"])
        WrappedCleanup.objects.update(due=timezone.now())
        self.assertEqual(wrapped.people.deletions()[0]["state"], "pending")
        wrapped.tick()
        self.assertEqual((self.mi.wrapped, wrapped.people.deletions()), ([], []))

    def test_account_deletion_deletes_the_wrapped_in_media_intel_even_after_the_cascade(self):
        written = {"person_id": PERSON_A, "name": "Ada Lovelace"}
        self.people_ready(linked_by="photo", made_here=True, tagged=written)
        self.mi.down = True
        # What account deletion's profile cleanup does (``deletion_profile``).
        with self.captureOnCommitCallbacks(execute=True):
            WrappedRequest.objects.filter(user=self.ada).delete()
        self.assertFalse(WrappedRequest.objects.exists())
        self.assertEqual(wrapped.people.deletions()[0]["clears_name"], True, "the record outlives the request")
        self.mi.down = False
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        WrappedCleanup.objects.update(due=timezone.now())
        wrapped.tick()
        self.assertEqual(self.deleted()[-1]["clear_name"], written)
        self.assertEqual((self.mi.wrapped, self.mi.people[0]["named"]), ([], False))
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_deleting_the_account_deletes_the_wrapped_at_once_when_media_intel_answers(self):
        row = self.people_ready()
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        self.assertEqual(self.deleted(), [{"wrapped_id": row.show["wrapped_id"]}])
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_a_wrapped_another_live_request_shows_waits_for_that_one(self):
        row = self.people_ready()
        other = User.objects.create(email="grace@example.test", first_name="Grace")
        WrappedRequest.objects.create(user=other, year=2026, state=State.READY, maker=PEOPLE, show_id=row.show_id,
                                      show=dict(row.show))
        self.withdraw()
        self.assertEqual(self.deleted(), [])
        self.assertEqual(wrapped.people.deletions()[0]["state"], "in_use")
        self.assertEqual(len(self.mi.wrapped), 1)

    def test_a_cut_listed_for_deletion_before_it_was_automatic_is_only_listed(self):
        row = self.people_ready()
        wrapped_id = row.show["wrapped_id"]
        # As the release before this one withdrew a cut made here: an event for the report, nothing else.
        WrappedEvent.objects.create(request=row, kind="cut_to_delete",
                                    detail={"cut_id": CUT, "wrapped_id": wrapped_id, "reason": "withdrawn"})
        WrappedRequest.objects.filter(pk=row.pk).update(state=State.WITHDRAWN, show=None, show_id=None)
        report = io.StringIO()
        call_command("wrapped_people_report", stdout=report)
        self.assertEqual(json.loads(report.getvalue())["legacy_cuts_to_delete"],
                         [{"cut_id": CUT, "wrapped_id": wrapped_id}])
        wrapped.tick()
        self.assertEqual((self.deleted(), len(self.mi.wrapped)), ([], 1))

    def without_a_cut(self, **show):
        """The member's request as it is when its photo match named the person but no cut was chosen yet."""
        row = self.people_ready(linked_by="photo", tagged={"person_id": PERSON_A, "name": "Ada Lovelace"}, **show)
        row.show = {key: value for key, value in row.show.items()
                    if key not in ("wrapped_id", "cut_id", "made_here", "render_id")}
        row.state, row.show_id = State.FAILED, None
        row.save(update_fields=["show", "state", "show_id"])
        return row

    def test_a_name_written_before_a_cut_was_chosen_is_cleared_on_withdrawal(self):
        self.without_a_cut()
        self.withdraw()
        self.assertEqual(self.deleted(), [{"clear_name": {"person_id": PERSON_A, "name": "Ada Lovelace"}}])
        self.assertEqual(self.mi.people[0]["named"], False)
        self.assertEqual(len(self.mi.wrapped), 1, "the person's cut made in advance was never this request's")
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_a_name_written_on_the_wrong_person_is_cleared_when_the_member_is_relinked(self):
        row = self.people_ready(linked_by="photo", tagged={"person_id": PERSON_A, "name": "Ada Lovelace"})
        WrappedRequest.objects.filter(pk=row.pk).update(state=State.FAILED)
        self.mi.tag(PERSON_B, "Ada King", cut_id="dddddddd-0000-4000-8000-000000000002")
        with self.captureOnCommitCallbacks(execute=True):
            wrapped.people.set_link(None, row.pk, PERSON_B)
        self.assertEqual(self.deleted(), [{"clear_name": {"person_id": PERSON_A, "name": "Ada Lovelace"}}])
        self.assertEqual(self.mi.people[0]["named"], False)
        # The earlier person's cut was found already made: it stays theirs.
        self.assertIn(CUT, [entry["cut_id"] for entry in self.mi.wrapped])
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_a_wrapped_whose_making_lost_its_answer_is_deleted_on_account_deletion(self):
        # ``create_wrapped`` timed out after media-intel made the person's Wrapped (at 10:46:06).
        row = self.without_a_cut(making=True, started_at="2026-12-21T10:40:00+00:00")
        wrapped_id = self.mi.wrapped[0]["wrapped_id"]
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        self.assertFalse(WrappedRequest.objects.filter(pk=row.pk).exists())
        self.assertEqual(self.deleted(), [{"wrapped_id": wrapped_id,
                                           "clear_name": {"person_id": PERSON_A, "name": "Ada Lovelace"}}])
        self.assertEqual((self.mi.wrapped, self.mi.people[0]["named"]), ([], False))
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_a_lost_wrapped_another_live_request_shows_is_reported_in_use(self):
        row = self.without_a_cut(making=True, started_at="2026-12-21T10:40:00+00:00")
        other = User.objects.create(email="grace@example.test", first_name="Grace")
        WrappedRequest.objects.create(user=other, year=2026, state=State.READY, maker=PEOPLE, show_id=CUT,
                                      show={**row.show, "wrapped_id": self.mi.wrapped[0]["wrapped_id"],
                                            "cut_id": CUT, "linked_by": "name"})
        self.withdraw()
        self.assertEqual(self.deleted(), [])
        [waiting] = wrapped.people.deletions()
        self.assertEqual((waiting["kind"], waiting["state"]), ("made_after", "in_use"))
        self.assertEqual(len(self.mi.wrapped), 1)

    def test_the_report_still_prints_when_media_intel_cannot_list_its_wrapped(self):
        self.without_a_cut(making=True, started_at="2026-12-21T10:40:00+00:00")
        self.mi.down = True
        self.withdraw()
        self.mi.down = False
        listed = self.mi.tool_list_wrapped
        answers = iter([listed])

        def flaky():
            # The report's own read of People gets an answer; the next listing is refused.
            answer = next(answers, None)
            if answer is None:
                raise Refused("media-intel is busy.")
            return answer()

        self.mi.tool_list_wrapped = flaky
        report = io.StringIO()
        call_command("wrapped_people_report", stdout=report)
        printed = json.loads(report.getvalue())
        [entry] = printed["wrapped_to_delete"]
        self.assertEqual((entry["kind"], entry["state"], entry["in_use_unknown"]), ("made_after", "failed", True))
        self.assertIn("legacy_cuts_to_delete", printed)

    def test_when_more_than_one_wrapped_could_be_the_lost_one_an_operator_decides(self):
        self.without_a_cut(making=True, started_at="2026-12-21T10:40:00+00:00")
        self.mi.wrapped.append({**self.mi.wrapped[0], "wrapped_id": str(uuid.uuid4()),
                                "created_at": "2026-12-22T09:00:00Z"})
        self.withdraw()
        self.assertEqual(self.deleted(), [])
        [waiting] = wrapped.people.deletions()
        self.assertEqual((waiting["kind"], waiting["state"]), ("made_after", "failed"))
        # Never asked again every five minutes: only once its name may be kept no longer.
        self.mi.calls.clear()
        wrapped.tick()
        self.assertNotIn("list_wrapped", [tool for tool, _ in self.mi.calls])
        self.assertEqual(len(self.mi.wrapped), 2)

    def test_a_name_media_intel_never_confirms_is_dropped_after_thirty_days(self):
        row = self.people_ready(linked_by="photo", made_here=True,
                                tagged={"person_id": PERSON_A, "name": "Ada Lovelace"})
        self.mi.down = True
        self.withdraw()
        [prefix] = WrappedCleanup.objects.values_list("prefix", flat=True)
        self.assertIn("/Ada Lovelace", prefix)
        later = timezone.now() + timedelta(days=31)
        with patch("django.utils.timezone.now", return_value=later):
            WrappedCleanup.objects.update(due=later)
            wrapped.tick()
            [prefix] = WrappedCleanup.objects.values_list("prefix", flat=True)
            self.assertNotIn("Ada Lovelace", prefix)
            [entry] = wrapped.people.deletions()
            self.assertEqual((entry["state"], entry["name_not_cleared"], entry["clears_name"]),
                             ("failed", True, False))
            # The video's deletion goes on, without the name.
            self.mi.down = False
            WrappedCleanup.objects.update(due=later)
            wrapped.tick()
            self.assertEqual(self.deleted()[-1], {"wrapped_id": row.show["wrapped_id"]})
            self.assertEqual(self.mi.wrapped, [])
            # The name is still on the person: the record stays, for an operator, and is never run again.
            [entry] = wrapped.people.deletions()
            self.assertEqual((entry["kind"], entry["state"], entry["name_not_cleared"], entry["person_id"]),
                             ("name", "failed", True, PERSON_A))
            self.mi.calls.clear()
            wrapped.tick()
            self.assertEqual(self.deleted(), [])
        self.assertEqual(self.mi.people[0], {"person_id": PERSON_A, "name": "Ada Lovelace", "named": True})
        self.assertNotIn("Ada Lovelace", WrappedCleanup.objects.get().prefix)

    def test_a_failed_people_video_is_made_again_on_opening_once_its_host_is_allowed(self):
        self.people_failed()
        self.assertEqual(self.status()["state"], "ready")
        self.assertEqual(self.row().show["read_retries"], 1)
        self.assertTrue(WrappedEvent.objects.filter(request=self.row(), kind="auto_started",
                                                    detail__previous=State.FAILED, detail__retry=1).exists())

    def test_reads_retry_a_failed_people_video_at_most_three_times_ten_minutes_apart(self):
        self.people_failed()
        refused = mi.ShowError("unapproved_destination", transient=False)
        for attempt in (1, 2, 3):
            with patch.object(mi, "checked_link", side_effect=refused):
                self.assertEqual(self.status()["state"], "failed")
            self.assertIn("start_render", self.tools())
            self.assertEqual(self.row().show["read_retries"], attempt)
            # Not again within ten minutes, and that read asks media-intel nothing.
            cache.clear()
            self.mi.calls.clear()
            self.assertEqual(self.status()["state"], "failed")
            self.assertEqual(self.mi.calls, [])
            row = self.row()
            row.show["read_retried_at"] = (timezone.now() - timedelta(minutes=11)).isoformat()
            row.save(update_fields=["show"])
        # After three, another photo or an operator retries it.
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.mi.calls, [])

    def test_an_operators_failed_people_video_is_not_made_again_by_a_read(self):
        self.people_failed()
        wrapped.set_state(self.ada, self.row().pk, state="failed")
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.mi.calls, [])

    def test_a_show_left_waiting_for_an_admin_is_withdrawn_and_the_tagged_person_used(self):
        self.mi.outcome = "weak"
        self.to_queue()
        row = self.row()
        show_id = str(row.show_id)
        self.assertEqual((row.state, row.failure_code), (State.NEEDS_ATTENTION, "weak_match"))
        cache.clear()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        self.assertEqual(self.status()["state"], "ready")
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual(WrappedCleanup.objects.count(), 0)
        self.assertEqual(self.row().maker, PEOPLE)

    def test_a_failed_show_waits_on_the_worker_when_media_intel_is_slow_to_render(self):
        self.failed_show()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        self.mi.renders[CUT] = {"id": "eeeeeeee-0000-4000-8000-000000000001", "state": "running"}
        self.assertEqual(self.status()["state"], "making")
        self.mi.renders[CUT]["state"] = "done"
        self.due()
        wrapped.tick()
        self.assertEqual(self.status()["state"], "ready")

    def test_one_heavy_call_at_a_time_also_on_opening_wrapped(self):
        self.failed_show()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        cache.add(wrapped.people.HEAVY_KEY, 1, wrapped.people.HEAVY_GAP)
        self.assertEqual(self.status()["state"], "queued")
        self.assertEqual(self.tools(), ["list_people", "list_wrapped"])

    def test_nobody_is_started_without_their_consent_standing(self):
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        # Never opted in: the status asks media-intel nothing and starts nothing.
        status = self.status()
        self.assertEqual((status["state"], self.mi.calls, WrappedRequest.objects.count()), ("none", [], 0))
        self.failed_show()
        self.call(views.WrappedView, "delete", self.ada)
        self.mi.calls.clear()
        # Deleting their Wrapped ends the consent: it is never made again until they ask.
        self.assertEqual(self.status()["state"], "withdrawn")
        self.assertEqual((self.mi.calls, WrappedRequest.objects.exclude(state=State.WITHDRAWN).count()), ([], 0))

    def test_an_untagged_or_ambiguous_member_keeps_the_photo_path(self):
        self.failed_show()
        status = self.status()
        self.assertEqual((status["state"], status["photo"]["live_capture"]), ("failed", True))
        cache.clear()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        self.mi.tag(PERSON_B, "Ada Lovelace")
        status = self.status()
        self.assertEqual((status["state"], status["failure"]["code"]), ("failed", "could_not_make"))
        self.assertEqual(self.row().maker, MEDIA_INTEL)
        self.assertNotIn("start_render", self.tools())

    def test_status_reads_share_one_read_of_people(self):
        self.failed_show()
        for _ in range(3):
            self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.tools(), ["list_people", "list_wrapped"])
        # media-intel unreachable: the member still gets their status.
        cache.clear()
        self.mi.down = True
        self.assertEqual(self.status()["state"], "failed")

    def test_a_member_waiting_for_a_person_is_started_once_their_name_is_unique(self):
        self.failed_show()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        self.mi.tag(PERSON_B, "Ada Lovelace")
        with patch.object(wrapped_capture, "authorise_commit"):
            PHOTO_START(self.ada, capture=None, photo=SimpleUploadedFile("live.jpg", photo(), "image/jpeg"),
                        consent_version=wrapped.CONSENT_VERSION, photo_match=True, platform="macos")
        row = self.row()
        self.assertEqual((row.maker, row.state, row.failure_code), (PEOPLE, State.NEEDS_ATTENTION, "name_ambiguous"))
        # The second person is renamed in People: the next read after the kept copy expires starts it.
        self.mi.people[1]["name"] = "Ada Byron"
        self.assertEqual(self.status()["state"], "needs_attention")
        cache.clear()
        self.assertEqual(self.status()["state"], "ready")

    # ------------------------------------------- an operator's link by email (wrapped_link_emails)

    def link_emails(self, entries):
        out = io.StringIO()
        call_command("wrapped_link_emails", stdin=io.StringIO(json.dumps(entries)), stdout=out)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        return {line["email"]: line["result"] for line in lines if "email" in line}

    def test_an_operator_linked_member_sees_their_wrapped_with_no_photo_or_consent(self):
        # Tagged under a name that is not theirs, so no name match would ever find them.
        self.mi.tag(PERSON_A, "Ada - MLAI", cut_id=CUT)
        self.assertFalse(CommunityMemberConsent.objects.exists())
        self.assertEqual(self.link_emails({"ADA@Example.test": PERSON_A}), {"ADA@Example.test": "linked"})
        row = self.row()
        self.assertEqual((row.maker, row.state, row.show_id, row.show["person_id"], row.show["linked_by"]),
                         (PEOPLE, State.READY, uuid.UUID(CUT), PERSON_A, "operator"))
        self.assertEqual(row.consent_version, wrapped.OPERATOR_LINK_VERSION)
        self.mi.calls.clear()
        status = self.status()
        self.assertEqual(status["state"], "ready", status)
        self.assertTrue(status["video"]["url"])
        self.assertEqual(self.mi.calls, [])
        # No consent was asked for or recorded, and no photo was taken.
        self.assertFalse(CommunityMemberConsent.objects.exists())
        self.assertIsNone(row.selfie)
        # Running it again changes nothing.
        events = row.events.count()
        self.assertEqual(self.link_emails({"ada@example.test": PERSON_A}), {"ada@example.test": "already_linked"})
        self.assertEqual((self.row().pk, self.row().state, self.row().events.count()), (row.pk, State.READY, events))
        self.assertNotIn("start_render", self.tools())
        # Deleting their Wrapped still works, and it is never made again, by a read or by the operator's link.
        self.assertEqual(self.call(views.WrappedView, "delete", self.ada).status_code, 200)
        self.mi.calls.clear()
        cache.clear()
        self.assertEqual(self.status()["state"], "withdrawn")
        self.assertEqual(self.mi.calls, [])
        self.assertEqual(self.link_emails({"ada@example.test": PERSON_A}), {"ada@example.test": "withdrawn"})
        self.assertFalse(WrappedRequest.objects.exclude(state=State.WITHDRAWN).exists())

    def test_an_operator_link_replaces_a_name_match_to_someone_else(self):
        self.failed_show()
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        other = "dddddddd-0000-4000-8000-000000000002"
        self.mi.tag(PERSON_B, "Ada - MLAI", cut_id=other)
        self.assertEqual(self.status()["state"], "ready")
        self.assertEqual(self.row().show["person_id"], PERSON_A)
        # Within 30 seconds of that render the relinked request waits for the worker.
        self.assertEqual(self.link_emails({"ada@example.test": PERSON_B}), {"ada@example.test": "linked"})
        row = self.row()
        self.assertEqual((row.state, row.show_id, row.video, row.show["person_id"]),
                         (State.QUEUED, uuid.UUID(other), None, PERSON_B))
        cache.delete(wrapped.people.HEAVY_KEY)
        self.due()
        wrapped.tick()
        row = self.row()
        self.assertEqual((row.state, row.show_id, row.show["person_id"]), (State.READY, uuid.UUID(other), PERSON_B))

    def test_an_operator_linked_failed_video_is_made_again_on_opening_with_no_consent(self):
        self.mi.tag(PERSON_A, "Ada - MLAI", cut_id=CUT)
        with patch.object(mi, "checked_link", side_effect=mi.ShowError("unapproved_destination", transient=False)):
            self.assertEqual(self.link_emails({"ada@example.test": PERSON_A}), {"ada@example.test": "linked"})
        self.assertEqual(self.row().state, State.FAILED)
        self.assertFalse(CommunityMemberConsent.objects.exists())
        cache.clear()
        status = self.status()
        self.assertEqual(status["state"], "ready", status)
        self.assertTrue(WrappedEvent.objects.filter(request=self.row(), kind="auto_started",
                                                    detail__linked_by="operator",
                                                    detail__consent_version=wrapped.OPERATOR_LINK_VERSION).exists())
        self.assertFalse(CommunityMemberConsent.objects.exists())

    def test_an_operator_link_needs_one_account_and_a_named_person(self):
        self.mi.tag(PERSON_A, "Ada - MLAI", cut_id=CUT)
        bea = User.objects.create(email="bea@example.test", first_name="Bea")
        UserEmailAlias.objects.create(user=bea, email="bea.old@example.test")
        gone = User.objects.create(email="gone@example.test", is_active=False)
        results = self.link_emails({
            "nobody@example.test": PERSON_A, "bea.old@example.test": PERSON_A, gone.email: PERSON_A,
            "ada@example.test": PERSON_B, "bea@example.test": "not-a-person",
        })
        self.assertEqual(results, {
            "nobody@example.test": "no_account", "bea.old@example.test": "no_account",
            "gone@example.test": "no_account", "ada@example.test": "unknown_person",
            "bea@example.test": "unknown_person",
        })
        self.assertFalse(WrappedRequest.objects.exists())
        # A verified alias finds the account.
        UserEmailAlias.objects.filter(user=bea).update(verified_at=timezone.now())
        self.assertEqual(self.link_emails({"Bea.Old@example.test": PERSON_A}), {"Bea.Old@example.test": "linked"})
        self.assertEqual(wrapped.current(bea).show["person_id"], PERSON_A)

    def test_a_leftover_show_withdrawal_never_blocks_the_people_route(self):
        row = self.failed_show()
        leftover = shows_cleanup(row.pk)
        WrappedCleanup.objects.create(prefix=leftover, due=timezone.now() + timedelta(minutes=5))
        self.assertTrue(maker._withdrawing(row))
        self.mi.tag(PERSON_A, "Ada Lovelace", cut_id=CUT)
        with patch.object(wrapped_capture, "authorise_commit"):
            started = PHOTO_START(
                self.ada, capture=None, photo=SimpleUploadedFile("live.jpg", photo(), "image/jpeg"),
                consent_version=wrapped.CONSENT_VERSION, photo_match=True, platform="macos")
        self.assertEqual((started.pk, started.maker), (row.pk, PEOPLE))
        self.assertEqual(self.status()["state"], "ready")
        # The withdrawal still runs on its own, once.
        WrappedCleanup.objects.update(due=timezone.now())
        self.assertEqual(wrapped.clean_objects(), 1)
        self.assertEqual((WrappedCleanup.objects.count(), wrapped.clean_objects()), (0, 0))
        self.assertEqual(self.tools().count("withdraw_wrapped_show"), 1)

    def test_a_confirmed_withdrawal_clears_its_cleanup_whenever_it_runs(self):
        for prefix in (show_cleanup(uuid.uuid4()), shows_cleanup(uuid.uuid4())):
            target = prefix + "@" + mi.destination()
            WrappedCleanup.objects.create(prefix=target, due=timezone.now() + timedelta(minutes=5))
            self.assertTrue(wrapped.purge(target))
            self.assertFalse(WrappedCleanup.objects.filter(prefix=target).exists())
        self.assertEqual(self.tools(), ["withdraw_wrapped_show", "withdraw_wrapped_show"])

    def test_withdrawing_withdraws_the_show_in_media_intel(self):
        self.made()
        self.assertEqual(self.status()["state"], "ready")
        show_id = str(self.row().show_id)
        self.call(views.WrappedView, "delete", self.ada)
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual((self.bucket.names(), WrappedCleanup.objects.count()), ([], 0))
        self.assertFalse(CommunityMemberConsent.objects.filter(purpose=wrapped.PHOTO_MATCH).last().granted)

    def test_a_withdrawal_media_intel_misses_is_retried_by_the_worker(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        self.mi.down = True
        self.call(views.WrappedView, "delete", self.ada)
        self.assertEqual(WrappedCleanup.objects.filter(prefix=show_cleanup(show_id) + "@" + mi.destination()).count(), 1)
        self.mi.down = False
        WrappedCleanup.objects.update(due=timezone.now())
        out = io.StringIO()
        call_command("process_wrapped", stdout=out)
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual(WrappedCleanup.objects.count(), 0)

    def test_job_and_pending_deletion_stay_bound_to_the_first_workspace(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        dest = mi.destination()
        with self.settings(MEDIA_INTEL_WORKSPACE_ID="other", COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE="other"), \
                patch.object(mi.requests, "post") as send:
            self.assertTrue(mi.approved_matcher())
            self.due()
            wrapped.tick()
            self.assertEqual(self.row().state, "queued")
            self.call(views.WrappedView, "delete", self.ada)
            self.assertIn(show_id, self.mi.shows)
            cleanup = WrappedCleanup.objects.get()
            self.assertEqual(cleanup.prefix, show_cleanup(show_id) + "@" + dest)
            self.assertFalse(wrapped.purge(cleanup.prefix))
            send.assert_not_called()
        WrappedCleanup.objects.update(due=timezone.now())
        with self.settings(COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED=False,
                           COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False, COMMUNITY_CHAT_WRAPPED_AU_BUCKET=""):
            wrapped.tick()
        self.assertNotIn(show_id, self.mi.shows)
        self.assertFalse(WrappedCleanup.objects.exists())

    def earlier_copy(self):
        """A ready request whose files an earlier release copied into the Australian bucket."""
        self.made()
        row = self.row()
        folder = f"wrapped/au/wrapped.test/{row.pk}/show/0123456789abcdef/"
        refs = []
        for name, data, kind in (("video.mp4", MP4, wrapped.VIDEO_TYPE), ("poster.jpg", poster(), wrapped.POSTER_TYPE)):
            ref = wrapped_storage.put(folder + name, io.BytesIO(data), kind)
            refs.append({**ref, "content_type": kind, "size_bytes": len(data)})
        maker.mi.withdraw_show(row.show_id)
        WrappedRequest.objects.filter(pk=row.pk).update(video=refs[0], poster=refs[1], show_id=None, show=None)
        return self.row()

    def test_an_earlier_copy_is_still_served_from_its_bucket(self):
        row = self.earlier_copy()
        self.assertTrue(self.status()["video"]["url"].startswith("https://storage.example.test/wrapped/au/"))
        self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        video = self.client.get(f"/wrapped/{self.row().share_code}/video.mp4")
        self.assertTrue(video["Location"].startswith("https://storage.example.test/wrapped/au/"))
        self.assertEqual(wrapped.poster_bytes(row)[:3], b"\xff\xd8\xff")

    def test_cleanup_targets_original_bucket_even_after_config_change(self):
        self.earlier_copy()
        self.assertEqual(len(self.bucket.names("wrapped/au/wrapped.test/")), 2)
        self.assertFalse(self.legacy.counter)
        self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        code = self.row().share_code
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET="wrong.test"):
            result = self.call(views.WrappedView, "delete", self.ada)
            self.assertEqual(result.data["state"], "withdrawn")
            self.assertEqual(self.client.get(f"/wrapped/{code}").status_code, 404)
            self.assertEqual(WrappedCleanup.objects.count(), 1)
            self.assertEqual(len(self.bucket.names()), 2)
        WrappedCleanup.objects.update(due=timezone.now())
        wrapped.tick()
        self.assertFalse(self.bucket.names())
        self.assertFalse(WrappedCleanup.objects.exists())

    def forbid_storage(self):
        """Any Google storage call from here on fails, and is recorded."""
        return patch.object(wrapped_storage, "get_storage_bucket", side_effect=OSError("no Google storage"))

    def test_deleting_a_media_intel_wrapped_needs_no_google_storage(self):
        self.made()
        show_id = str(self.row().show_id)
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET=""), self.forbid_storage() as storage:
            self.assertEqual(self.call(views.WrappedView, "delete", self.ada).data["state"], "withdrawn")
            wrapped.tick()
            self.assertEqual(wrapped.worker_status()["cleanup_pending"], 0)
        storage.assert_not_called()
        self.assertNotIn(show_id, self.mi.shows)
        self.assertFalse(WrappedCleanup.objects.exists(), "no erasure is left outstanding")

    def test_account_deletion_of_a_media_intel_wrapped_needs_no_google_storage(self):
        self.made()
        show_id = str(self.row().show_id)
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET=""), self.forbid_storage() as storage:
            with self.captureOnCommitCallbacks(execute=True):
                self.ada.delete()
            wrapped.tick()
            self.assertEqual(wrapped.worker_status()["cleanup_pending"], 0)
        storage.assert_not_called()
        self.assertNotIn(show_id, self.mi.shows)
        self.assertFalse(WrappedCleanup.objects.exists())

    def earlier_copy_outlives_a_storage_outage(self, delete):
        """An earlier release's copy keeps its cleanup through a storage outage, and goes once storage is back."""
        row = self.earlier_copy()
        folder = f"wrapped/au/wrapped.test/{row.pk}/"
        self.assertEqual(len(self.bucket.names(folder)), 2)
        with self.forbid_storage() as storage:
            delete()
        storage.assert_called()
        self.assertTrue(WrappedCleanup.objects.filter(prefix=folder).exists(), "kept for a retry")
        WrappedCleanup.objects.update(due=timezone.now())
        wrapped.tick()
        self.assertEqual(self.bucket.names(folder), [])
        self.assertFalse(WrappedCleanup.objects.exists())

    def test_deleting_an_earlier_copy_still_empties_its_bucket(self):
        self.earlier_copy_outlives_a_storage_outage(lambda: self.call(views.WrappedView, "delete", self.ada))

    def test_account_deletion_of_an_earlier_copy_still_empties_its_bucket(self):
        def delete():
            with self.captureOnCommitCallbacks(execute=True):
                self.ada.delete()

        self.earlier_copy_outlives_a_storage_outage(delete)

    def test_account_deletion_removes_the_ready_video_in_media_intel(self):
        self.made()
        show_id = str(self.row().show_id)
        self.assertEqual(wrapped.admin_list()["generated_members"], 1)
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        self.assertNotIn(show_id, self.mi.shows)
        self.assertFalse(self.bucket.names())
        self.assertFalse(WrappedCleanup.objects.exists())
        self.assertEqual(wrapped.admin_list()["generated_members"], 0)

    def test_deleting_the_account_withdraws_the_show(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual(WrappedCleanup.objects.count(), 0)

    # ------------------------------------------------------------ a start whose answer was lost

    def test_an_unknown_start_is_withdrawn_by_reference_immediately(self):
        self.mi.lose_answer = {"start_wrapped_show"}
        self.assertEqual(self.start().data["state"], "failed")
        self.assertFalse(self.mi.shows)
        self.assertIn(("withdraw_wrapped_show", {"external_ref": str(self.row().pk)}), self.mi.calls)
        self.assertFalse(self.row().show or self.row().selfie)
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.assertEqual(self.tools().count("start_wrapped_show"), 1)

    def test_interrupted_start_is_cleaned_without_a_stored_portrait(self):
        with patch.object(wrapped.maker, "begin"):
            self.assertEqual(self.start().data["state"], "matching")
        self.assertIsNone(self.row().selfie)
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.assertEqual(self.row().state, "failed")
        self.assertIn(("withdraw_wrapped_show", {"external_ref": str(self.row().pk)}), self.mi.calls)
        self.assertEqual(self.bucket.counter, 0)

    def test_a_restart_waits_for_the_failed_show_to_be_withdrawn(self):
        self.to_queue()
        old = str(self.row().show_id)
        self.mi.down = True
        stopped = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "failed"},
                            request_id=self.row().pk)
        self.assertEqual(stopped.status_code, 200, stopped.data)
        self.mi.down = False
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.tools().count("start_wrapped_show"), 1)
        WrappedCleanup.objects.update(due=timezone.now())
        wrapped.tick()
        self.assertNotIn(old, self.mi.shows)
        self.assertEqual(self.start().data["state"], "queued")
        self.assertNotEqual(str(self.row().show_id), old)

    def test_delivery_never_downloads_the_whole_video(self):
        self.mi.video_seconds = self.mi.LINK_SECONDS + 10
        self.made()
        self.assertEqual(self.status()["state"], "ready")
        self.assertNotIn("whole", [how for key, how in self.mi.reads if key.endswith(".mp4")])

    def test_a_withdrawal_while_the_files_are_checked_keeps_nothing(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        self.mi.advance(show_id, "ready")
        real = maker._checked_files

        def check_then_withdraw(view):
            refs = real(view)
            self.call(views.WrappedView, "delete", self.ada)
            return refs

        self.due()
        with patch.object(maker, "_checked_files", side_effect=check_then_withdraw):
            wrapped.tick()
        row = self.row()
        self.assertEqual((row.state, row.video, row.show_id), ("withdrawn", None, None))
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual(self.bucket.names(), [])

    # ------------------------------------------------------------ operators and the worker

    def test_operators_leave_a_live_show_alone_except_to_stop_it(self):
        self.to_queue()
        pk = self.row().pk
        refused = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "queued"}, request_id=pk)
        self.assertEqual((refused.status_code, refused.data["error"]), (409, "made_by_media_intel"))
        upload = self.call(views.AdminWrappedUploadView, "post", self.operator, {
            "video": {"size_bytes": 10, "content_type": "video/mp4"},
            "poster": {"size_bytes": 10, "content_type": "image/jpeg"}}, request_id=pk)
        self.assertEqual(upload.status_code, 409)
        detail = self.call(views.AdminWrappedDetailView, "get", self.operator, request_id=pk).data["request"]
        self.assertEqual((detail["maker"], detail["show"]["state"]), ("media_intel", "queued"))
        show_id = str(self.row().show_id)
        stopped = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "failed"}, request_id=pk)
        self.assertEqual(stopped.status_code, 200, stopped.data)
        self.assertNotIn(show_id, self.mi.shows)

    def test_operators_can_take_a_ready_video_down_and_nothing_else(self):
        self.made()
        pk, show_id = self.row().pk, str(self.row().show_id)
        upload = self.call(views.AdminWrappedUploadView, "post", self.operator, {
            "video": {"size_bytes": 10, "content_type": "video/mp4"},
            "poster": {"size_bytes": 10, "content_type": "image/jpeg"}}, request_id=pk)
        self.assertEqual((upload.status_code, upload.data["error"]), (409, "automated_request"))
        links = self.status()["video"]
        stopped = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "failed"}, request_id=pk)
        self.assertEqual(stopped.status_code, 200, stopped.data)
        row = self.row()
        self.assertEqual((row.state, row.video, row.poster, row.show_id), ("failed", None, None, None))
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual((self.bucket.names(), WrappedCleanup.objects.count()), ([], 0))
        self.assertEqual(self.follow(links["url"]).status_code, 404)

    def test_turning_the_flag_off_still_follows_shows_already_under_way(self):
        self.to_queue()
        with self.settings(COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False):
            self.mi.advance(str(self.row().show_id), "ready")
            self.due()
            wrapped.tick()
            self.assertEqual(self.status()["state"], "ready")

    def test_worker_status_counts_shows(self):
        self.to_queue()
        status = wrapped.worker_status()
        self.assertEqual((status["shows_live"], status["photos_to_send"], status["shows_to_withdraw"]), (1, 0, 0))

    def test_a_ready_show_is_live_but_never_read_by_the_worker(self):
        self.made()
        status = wrapped.worker_status()
        self.assertEqual((status["shows_live"], status["shows_due"], status["holding_media"]), (1, 0, 1))
        reads = self.tools().count("get_wrapped_show")
        WrappedRequest.objects.update(sync_after=timezone.now())
        self.assertEqual(wrapped.tick()["shows_read"], 0)
        self.assertEqual(self.tools().count("get_wrapped_show"), reads)
