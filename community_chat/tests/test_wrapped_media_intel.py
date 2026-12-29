"""MLAI Wrapped made by media-intel, end to end through the member and admin endpoints.

media-intel is ``FakeMediaIntel``, a labelled stand-in for its show tools; no
test reaches a real media-intel. Storage is the in-memory ``FakeBucket``.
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
from crm.models import Contact, CrmEvent, EventRegistration
from community_chat import wrapped, wrapped_media_intel as maker, wrapped_storage, wrapped_views as views
from community_chat.onboarding_models import CommunityMemberConsent, CommunityMemberProfile
from community_chat.wrapped_models import MEDIA_INTEL, WrappedCleanup, WrappedRequest, show_cleanup
from core.models import User
from roo.models import PointsAdmin

from .wrapped_fixtures import ASSETS, MI_SETTINGS, MP4, PERSON_A, PERSON_B, FakeBucket, FakeMediaIntel, photo

STATS = {"year": 2026, "as_of": "2026-12-23T01:00:00+00:00",
         "columns": {"Roo points earned": "120", "Level": "7", "Rank": "Prompt Heckler"}}
BADGES = [{"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"}]
State = WrappedRequest.State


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
        self.real_attendance = wrapped_attendance.attendance
        self.attendance = self.enterContext(patch.object(
            wrapped_attendance, "attendance", return_value={("hack night", "2026-03")}))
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

    @override_settings(DEFAULT_BACKEND_URL="https://api.example.test")
    def test_account_bound_capture_through_review_with_real_registration(self):
        self.attendance.side_effect = self.real_attendance
        device = SimpleNamespace(client_id="mlai-chat-ios", installation_id=uuid.uuid4(),
                                 origin="mlaichat://callback", platform="ios", device_name="Test phone",
                                 public_key="a" * 64)
        credentials = issue_account_session(self.ada, device)
        member = APIClient()
        member.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials.access_token}")
        base = "/api/v1/community-chat/wrapped/"
        choices = {"consent_version": wrapped.CONSENT_VERSION}
        moment = datetime(2026, 3, 9, tzinfo=tz.utc)
        event = CrmEvent.objects.create(name="Hack Night", luma_event_id="evt-test", start_at=moment)
        contact = Contact.objects.create(email=self.ada.email, user=self.ada, source="luma")
        registration = EventRegistration.objects.create(event=event, contact=contact)
        self.assertEqual(member.post(base + "capture/", choices, format="json").status_code, 409)
        registration.checked_in_at = moment
        registration.save()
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
            user=self.ada, purpose=wrapped.PHOTO_MATCH, policy_version="wrapped-au-2", granted=True).exists())
        registration.removed_at = timezone.now()
        registration.save()
        self.due()
        wrapped.tick()
        self.assertEqual(member.get(base).data["state"], "failed")
        self.assertFalse(self.mi.shows)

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

    # ------------------------------------------------------------ the flag

    def test_no_operator_fallback_when_the_flag_is_off(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False):
            self.assertEqual(self.start().status_code, 404)
        self.assertIsNone(self.row())
        self.assertFalse(self.bucket.counter)
        self.assertEqual(self.mi.calls, [])

    def test_unapproved_storage_blocks_processing_before_matching(self):
        for attr, value in (("name", "other"), ("location", "EU"), ("versioning_enabled", True),
                            ("default_event_based_hold", True), ("iam_configuration", None),
                            ("iam_configuration", SimpleNamespace(public_access_prevention="inherited",
                                                                  uniform_bucket_level_access_enabled=True)),
                            ("iam_configuration", SimpleNamespace(public_access_prevention="enforced",
                                                                  uniform_bucket_level_access_enabled=False)),
                            ("retention_period", 30), ("soft_delete_policy", SimpleNamespace(retention_duration_seconds=30))):
            with patch.object(self.bucket, attr, value):
                self.assertEqual(self.start().status_code, 404)
        self.assertFalse(self.mi.calls)
        self.assertIsNone(self.row())

    def test_default_bucket_cannot_be_reused_for_live_capture(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET=self.legacy.name):
            self.assertFalse(wrapped_storage.approved_bucket())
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
        kinds = list(row.events.values_list("kind", flat=True))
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
        self.assertTrue(ready["video"]["url"].startswith("https://storage.example.test/wrapped/"))
        stored = self.bucket.names()
        self.assertEqual([name.rsplit("/", 1)[1] for name in stored], ["poster.jpg", "video.mp4"])
        self.assertEqual(self.bucket.objects[stored[1]].data, MP4)
        row = self.row()
        self.assertEqual((row.poster["width"], row.poster["height"]), (1200, 630))
        self.assertEqual((row.sync_after, WrappedCleanup.objects.count()), (None, 0))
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
        self.assertEqual(len(self.bucket.names()), 2)
        self.call(views.WrappedShareView, "post", self.ada, {"public": False})
        self.assertEqual(self.client.get(base + "/poster.jpg").status_code, 404)

    def test_delivery_retires_the_processor_copy_before_member_deletion(self):
        self.made()
        self.assertEqual(self.mi.shows, {})
        self.assertFalse(self.row().show or self.row().show_id)
        self.assertEqual(len(self.bucket.names()), 2)
        self.assertTrue(self.status()["seasonal"])
        self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        self.call(views.WrappedView, "delete", self.ada)
        self.assertFalse(self.row().video or self.row().poster or self.row().share_code or self.row().show)
        self.assertEqual(self.bucket.names(), [])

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
        self.made(video=b"<html>error page</html>")
        row = self.row()
        self.assertEqual((row.state, row.video, row.show_id), ("failed", None, None))
        self.assertEqual(self.bucket.names(), [])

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

    def test_each_media_link_must_come_from_the_expected_show(self):
        for link, valid_reads in (("video", 1), ("poster", 2)):
            with self.subTest(link=link):
                self.to_queue()
                show_id = str(self.row().show_id)
                self.mi.advance(show_id, "ready")
                ready = self.mi.view(show_id)
                replies = [ready] * valid_reads + [{**ready, "show_id": PERSON_B}]
                self.due()
                with patch.object(mi, "get_show", side_effect=replies), patch.object(
                    mi, "download", wraps=mi.download,
                ) as download:
                    wrapped.tick()
                self.assertEqual(download.call_count, valid_reads - 1)
                self.assertEqual(self.row().state, "failed")
                self.assertFalse(self.mi.shows or self.bucket.names())
                self.assertFalse(self.row().events.filter(kind="video_ready").exists())

    def test_attendance_lost_during_copy_retires_both_copies_without_delivery(self):
        copy = maker._copy

        def revoke_after_copy(row, view):
            files = copy(row, view)
            self.attendance.return_value = set()
            return files

        with patch.object(maker, "_copy", side_effect=revoke_after_copy):
            self.made()
        row = self.row()
        self.assertEqual(self.bucket.counter, 2)
        self.assertEqual((row.state, row.video, row.poster), ("failed", None, None))
        self.assertFalse(row.events.filter(kind="video_ready").exists())
        self.assertFalse(self.mi.shows or self.bucket.names())

    def test_lost_poster_write_response_purges_the_attempt_and_allows_a_retry(self):
        put = wrapped_storage.put

        def lose_response(key, data, content_type):
            result = put(key, data, content_type)
            if content_type == wrapped.POSTER_TYPE:
                raise OSError("lost response")
            return result

        with patch.object(wrapped_storage, "put", side_effect=lose_response):
            self.made()
        self.assertEqual((self.bucket.counter, self.bucket.names()), (2, []))
        self.assertEqual(self.row().state, "making")
        self.due()
        wrapped.tick()
        self.assertEqual(self.row().state, "ready")
        self.assertEqual(self.row().events.filter(kind="video_ready").count(), 1)

    # ------------------------------------------------------------ withdrawal and deletion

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
            self.assertTrue(mi.approved_deployment())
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

    def test_cleanup_targets_original_bucket_even_after_config_change(self):
        self.made()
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

    def test_account_deletion_removes_ready_private_files(self):
        self.made()
        self.assertEqual(wrapped.admin_list()["generated_members"], 1)
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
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

    def test_a_video_slower_to_download_than_its_links_live_still_gets_its_poster(self):
        self.to_queue()
        show_id = str(self.row().show_id)
        self.mi.advance(show_id, "ready")
        first = self.mi.view(show_id)
        self.mi.video_seconds = self.mi.LINK_SECONDS + 10
        self.due()
        wrapped.tick()
        self.assertEqual(self.status()["state"], "ready")
        # The poster link that came with the video link had expired by the time the video was in.
        with self.assertRaises(mi.ShowError):
            mi.download(first["poster_url"], max_bytes=wrapped.MAX_POSTER_BYTES)

    def test_a_withdrawal_while_the_video_is_copied_keeps_nothing(self):
        self.to_queue()
        self.mi.advance(str(self.row().show_id), "ready")
        real = maker._copy

        def copy_then_withdraw(row, view):
            refs = real(row, view)
            self.call(views.WrappedView, "delete", self.ada)
            return refs

        self.due()
        with patch.object(maker, "_copy", side_effect=copy_then_withdraw):
            wrapped.tick()
        self.assertEqual(self.row().state, "withdrawn")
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
