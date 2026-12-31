"""MLAI Wrapped self-serve: opt-in, private media, operator queue, sharing and cleanup."""

import io
import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image, PngImagePlugin
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import wrapped, wrapped_storage, wrapped_views as views
from community_chat.onboarding_models import CommunityMemberConsent, CommunityMemberProfile
from community_chat.volunteer.models import VolunteerAttendance
from community_chat.wrapped_models import WrappedCleanup, WrappedEvent, WrappedRequest
from core.models import User
from roo.models import PointsAdmin

from .wrapped_fixtures import seed_operator
from .wrapped_fixtures import MP4, FakeBucket, photo, poster

STATS = {"year": 2026, "as_of": "2026-12-23T01:00:00+00:00",
         "columns": {"Roo points earned": "120", "Rank": "Prompt Heckler"}}
BADGES = [{"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"}]
CONSENT = {"consent_version": wrapped.CONSENT_VERSION, "consent_photo_match": "true"}


@override_settings(
    COMMUNITY_CHAT_WRAPPED_ENABLED=True, COMMUNITY_CHAT_WRAPPED_AUDIENCE="allowlist",
    COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL="CWRAPPED", COMMUNITY_CHAT_WRAPPED_YEAR=2026,
    COMMUNITY_CHAT_WRAPPED_SHARE_BASE_URL="https://chat.example.test",
    COMMUNITY_CHAT_WRAPPED_INVITE_URL="https://mlai.example.test/community",
    COMMUNITY_CHAT_WRAPPED_X_PLAYER_CARD_ENABLED=False,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="wrapped.example.test", COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test",
)
class WrappedSelfServeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.ada = User.objects.create(email="ada@example.test", first_name="Augusta", last_name="King")
        CommunityMemberProfile.objects.create(user=self.ada, first_name="Ada", last_name="Lovelace", status="approved")
        self.bob = User.objects.create(email="bob@example.test", first_name="Bob", last_name="Ng")
        self.operator = User.objects.create(email="op@example.test", first_name="Olive", slack_id="UOP")
        PointsAdmin.objects.create(slack_user_id="UOP", user=self.operator, role="admin")
        self.enterContext(self.settings(COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS=str(self.ada.pk)))
        self.bucket = FakeBucket()
        self.enterContext(patch.object(wrapped_storage, "get_storage_bucket", return_value=self.bucket))
        self.snapshot = self.enterContext(patch.object(wrapped, "member_snapshot", return_value=(STATS, BADGES)))
        self.slack = self.enterContext(
            patch("integrations.services.slack.SlackService.send_message", return_value=(True, "1.2")))
        self.enterContext(patch("community_chat.admin_views.is_mlai_admin_request", return_value=True))

    def test_no_camera_free_route_or_alternative_upload_is_available(self):
        self.assertEqual(self.client.post("/api/v1/community-chat/wrapped/stats/", {}).status_code, 404)
        self.assertNotIn("stats_only", self.status()["photo"])
        self.assertFalse(self.status()["seasonal"])
        self.assertFalse(WrappedRequest.objects.exists())

    # ------------------------------------------------------------ helpers

    def call(self, view, method, user, data=None, format="json", **kwargs):
        request = getattr(APIRequestFactory(), method)("/x/", data, format=format)
        force_authenticate(request, user=user)
        request.community_chat_client_id = "mlai-chat-desktop"
        request.community_chat_platform = "macos"
        response = view.as_view(throttle_classes=[])(request, **kwargs)
        response.render()
        return response

    def start(self, user=None, **fields):
        """Seed an existing operator request for historical cleanup and admin tests."""
        return seed_operator(user or self.ada, {**CONSENT, **fields})

    def assert_upload_retired(self, image):
        file = SimpleUploadedFile("me.jpg", image, content_type="image/jpeg")
        response = self.call(views.WrappedStartView, "post", self.ada, {**CONSENT, "photo": file}, format="multipart")
        self.assertEqual((response.status_code, response.data["error"]), (410, "live_capture_required"))
        self.assertEqual((WrappedRequest.objects.count(), self.bucket.names()), (0, []))
        self.assertFalse(CommunityMemberConsent.objects.exists())
        self.slack.assert_not_called()

    def status(self, user=None):
        return self.call(views.WrappedView, "get", user or self.ada).data

    def row(self, user=None):
        return wrapped.current(user or self.ada)

    def upload(self, row, video=MP4, image=None, declared_size=None):
        image = image or poster()
        body = {
            "video": {"size_bytes": declared_size or len(video), "content_type": "video/mp4", "width": 1920, "height": 1080},
            "poster": {"size_bytes": len(image), "content_type": "image/jpeg", "width": 1200, "height": 630},
        }
        begun = self.call(views.AdminWrappedUploadView, "post", self.operator, body, request_id=row.pk)
        self.assertEqual(begun.status_code, 200, begun.data)
        pending = WrappedRequest.objects.get(pk=row.pk).upload
        self.bucket.put(pending["video"]["key"], video, "video/mp4")
        self.bucket.put(pending["poster"]["key"], image, "image/jpeg")
        return self.call(views.AdminWrappedUploadCompleteView, "post", self.operator,
                         {"upload": begun.data["upload"]}, request_id=row.pk)

    def ready(self):
        self.assertEqual(self.start().status_code, 201)
        done = self.upload(self.row())
        self.assertEqual(done.status_code, 200, done.data)
        return self.row()

    def shared(self):
        self.ready()
        response = self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["share"]["url"].rsplit("/", 1)[1]

    # ------------------------------------------------------------ rollout

    def test_card_is_hidden_and_writes_refused_outside_the_rollout(self):
        hidden = self.status(self.bob)
        self.assertEqual((hidden["available"], hidden["state"], hidden["video"]), (False, "none", None))
        self.assertEqual(self.start(self.bob).data["error"], "wrapped_unavailable")
        self.assertEqual(self.call(views.WrappedShareView, "post", self.bob, {"public": True}).status_code, 404)
        with self.settings(COMMUNITY_CHAT_WRAPPED_ENABLED=False):
            self.assertFalse(self.status()["available"])
            self.assertEqual(self.start().status_code, 404)
        self.assertEqual((WrappedRequest.objects.count(), self.bucket.names()), (0, []))
        self.assertTrue(wrapped.in_audience(self.ada))
        self.assertFalse(self.status()["available"])  # Do not offer the retired picker on an older phone.

    def test_pilot_audience_is_the_allowlist_committee_and_volunteers(self):
        committee = User.objects.create(email="cal@example.test", slack_id="UCAL")
        PointsAdmin.objects.create(slack_user_id="UCAL", role="committee")
        retired = User.objects.create(email="old@example.test", slack_id="UOLD")
        PointsAdmin.objects.create(slack_user_id="UOLD", user=retired, role="committee", is_active=False)
        partner = User.objects.create(email="pat@example.test", slack_id="UPAT")
        PointsAdmin.objects.create(slack_user_id="UPAT", user=partner, role="partner")
        volunteer = User.objects.create(email="vera@example.test")
        VolunteerAttendance.objects.create(
            community="wrapped.example.test", user=volunteer, event_id="evt", checked_in_at=timezone.now(), source_id="s",
        )
        everyone = (self.ada, committee, volunteer, retired, partner, self.bob)
        with self.settings(COMMUNITY_CHAT_WRAPPED_AUDIENCE="pilot"):
            self.assertEqual([wrapped.in_audience(user) for user in everyone], [True, True, True, False, False, False])
        with self.settings(COMMUNITY_CHAT_WRAPPED_AUDIENCE="allowlist"):
            self.assertEqual([wrapped.in_audience(user) for user in everyone], [True] + [False] * 5)
        with self.settings(COMMUNITY_CHAT_WRAPPED_AUDIENCE="members"):
            self.assertTrue(all(wrapped.in_audience(user) for user in everyone))

    def test_a_member_keeps_their_wrapped_when_the_audience_narrows(self):
        self.ready()
        with self.settings(COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS=""):
            self.assertTrue(self.status()["available"])
            self.assertEqual(self.call(views.WrappedShareView, "post", self.ada, {"public": True}).status_code, 200)
            self.call(views.WrappedView, "delete", self.ada)
            self.assertFalse(self.status()["available"])
            self.assertEqual(self.start().status_code, 404)

    # -------------------------------------------------------------- opt in

    def test_historical_operator_request_keeps_its_existing_photo_consent_and_alerts(self):
        before = self.status()
        self.assertEqual((before["state"], before["working"], before["consent"]["version"]),
                         ("none", False, wrapped.CONSENT_VERSION))
        self.assertEqual([item["required"] for item in before["consent"]["items"]], [True])

        response = self.start(consent_pixel_character="true")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response["Cache-Control"], "no-store")
        body = response.data
        self.assertEqual((body["state"], body["working"], body["poll_after_seconds"]), ("queued", True, 30))
        self.assertEqual((body["name"], body["character"], body["photo"]["attempts"]), ("Ada Lovelace", True, 1))
        self.assertEqual(body["stats"], [{"label": "Roo points earned", "value": "120"},
                                         {"label": "Rank", "value": "Prompt Heckler"}])
        self.assertEqual((body["badges"], body["video"], body["share"]["public"]), (BADGES, None, False))
        self.assertEqual((body["candidates"], body["photos"]), ([], []))

        row = self.row()
        [name] = self.bucket.names()
        self.assertTrue(name.startswith(f"wrapped/{row.pk}/selfie/"))
        self.assertEqual(self.bucket.objects[name].cache_control, "private, no-store")
        self.assertEqual(row.selfie["key"], name)
        self.assertAlmostEqual(row.selfie_expires_at, timezone.now() + timedelta(hours=24), delta=timedelta(minutes=1))
        self.assertFalse(WrappedCleanup.objects.exists())

        consents = {row.purpose: row for row in CommunityMemberConsent.objects.filter(user=self.ada)}
        self.assertEqual(set(consents), {"wrapped_photo_match", "wrapped_pixel_character"})
        for consent in consents.values():
            self.assertEqual((consent.granted, consent.policy_version, consent.source),
                             (True, wrapped.CONSENT_VERSION, "mlai-chat-desktop"))
        event = WrappedEvent.objects.get(request=row)
        self.assertEqual((event.kind, event.actor, event.detail["platform"], event.detail["character"]),
                         ("started", self.ada, "macos", True))

        channel, text = self.slack.call_args.args
        self.assertEqual(channel, "CWRAPPED")
        self.assertIn("New MLAI Wrapped 2026 request from Ada Lovelace", text)
        self.assertIn("Pixel character: yes", text)
        self.assertEqual(row.alert_due, "")
        self.snapshot.assert_called_once()

    def test_an_unticked_optional_box_is_never_recorded_as_permission(self):
        self.assertEqual(self.start().status_code, 201)
        self.assertFalse(self.row().character)
        self.assertEqual(list(CommunityMemberConsent.objects.filter(user=self.ada).values_list("purpose", "granted")),
                         [("wrapped_photo_match", True)])
        self.assertIn("Pixel character: no", self.slack.call_args.args[1])

    def test_opt_in_needs_the_required_tick_and_the_current_wording(self):
        for fields in ({"consent_photo_match": "false"}, {"consent_photo_match": ""}, {"consent_photo_match": "maybe"}):
            self.assertEqual(self.start(**fields).data["error"], "consent_required")
        stale = self.start(consent_version="wrapped-2025")
        self.assertEqual((stale.status_code, stale.data["error"]), (409, "consent_version_changed"))
        self.assertEqual(stale.data["consent"]["version"], wrapped.CONSENT_VERSION)
        self.assertEqual((WrappedRequest.objects.count(), CommunityMemberConsent.objects.count(), self.bucket.names()),
                         (0, 0, []))

    def test_standalone_photos_are_rejected_regardless_of_type_or_size(self):
        for image in (photo(), photo("PNG"), b"not an image", b"0" * (wrapped.MAX_PHOTO_BYTES + 1)):
            self.assert_upload_retired(image)

    def test_an_upload_with_location_metadata_is_never_stored(self):
        exif = Image.Exif()
        exif[0x010F] = "PhoneMaker"
        self.assert_upload_retired(photo(exif=exif))

    def test_a_jpeg_carrying_a_second_picture_is_never_stored(self):
        extra = Image.new("RGB", (640, 480), (10, 200, 90))
        self.assert_upload_retired(photo("MPO", save_all=True, append_images=[extra]))

    def test_comments_and_text_in_uploads_are_never_stored(self):
        note = b"taken at 12 Example Street"
        text = PngImagePlugin.PngInfo()
        text.add_text("Comment", note.decode())
        for upload in (photo(comment=note), photo("PNG", pnginfo=text)):
            self.assertIn(note, upload)
            self.assert_upload_retired(upload)

    def test_one_wrapped_per_member_and_the_reserved_steps_change_nothing(self):
        self.assertEqual(self.start().status_code, 201)
        again = self.start()
        self.assertEqual((again.status_code, again.data["error"], again.data["state"]), (409, "wrong_state", "queued"))
        confirm = self.call(views.WrappedConfirmView, "post", self.ada, {"people": ["c1"], "exclude_photos": []})
        self.assertEqual((confirm.status_code, confirm.data["error"]), (410, "automatic_wrapped"))
        bad = self.call(views.WrappedConfirmView, "post", self.ada, {"people": "c1"})
        self.assertEqual((bad.status_code, bad.data["error"]), (410, "automatic_wrapped"))
        thumbnail = self.call(views.WrappedPhotoView, "get", self.ada, number=1)
        self.assertEqual((thumbnail.status_code, thumbnail.data["error"]), (404, "photo_not_found"))
        early = self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        self.assertEqual((early.status_code, early.data["error"]), (409, "wrong_state"))
        self.assertEqual((WrappedRequest.objects.count(), len(self.bucket.names())), (1, 1))

    def test_another_photo_replaces_the_first_until_attempts_run_out(self):
        self.start()
        first = self.row()
        asked = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "needs_photo"}, request_id=first.pk)
        self.assertEqual(asked.data["request"]["selfie"]["available"], False)
        self.assertEqual(self.bucket.names(), [])
        status = self.status()
        self.assertEqual((status["state"], status["working"], status["failure"]["code"]), ("needs_photo", False, "photo_unusable"))
        self.assertTrue(status["failure"]["message"])

        self.assertEqual(self.start().status_code, 201)
        second = self.row()
        self.assertEqual((second.pk, second.state, second.attempts, second.failure_code), (first.pk, "queued", 2, ""))
        self.assertIn("sent another photo", self.slack.call_args.args[1])
        self.assertEqual(self.snapshot.call_count, 1)

        for _ in range(2):
            wrapped.set_state(self.operator, first.pk, state="needs_photo")
            response = self.start()
        self.assertEqual((response.status_code, response.data["error"]), (409, "photo_attempts_exhausted"))
        self.assertEqual((self.row().attempts, self.bucket.names()), (3, []))

    # ------------------------------------------------------------ operator

    def test_operator_uploads_the_video_then_the_photo_is_deleted(self):
        self.start()
        row = self.row()
        selfie = self.call(views.AdminWrappedSelfieView, "get", self.operator, request_id=row.pk)
        self.assertEqual(selfie.status_code, 200)
        self.assertIn(row.selfie["key"], selfie.data["url"])
        self.assertEqual(self.bucket.signed[-1]["generation"], row.selfie["generation"])
        self.assertTrue(WrappedEvent.objects.filter(request=row, kind="photo_viewed", actor=self.operator).exists())
        making = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "making"}, request_id=row.pk)
        self.assertEqual(making.data["request"]["state"], "making")
        self.assertEqual(self.status()["poll_after_seconds"], 5)

        done = self.upload(row)
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual((done.data["request"]["state"], done.data["request"]["has_video"]), ("ready", True))
        self.assertEqual(done.data["request"]["selfie"], {
            "available": False, "content_type": None, "size_bytes": None, "delete_by": None,
        })
        names = self.bucket.names()
        self.assertEqual(len(names), 2)
        self.assertTrue(all(name.startswith(f"wrapped/{row.pk}/show/") for name in names))
        self.assertFalse(WrappedCleanup.objects.exists())
        gone = self.call(views.AdminWrappedSelfieView, "get", self.operator, request_id=row.pk)
        self.assertEqual((gone.status_code, gone.data["error"]), (404, "selfie_unavailable"))

        status = self.status()
        self.assertEqual((status["state"], status["working"]), ("ready", False))
        video = status["video"]
        self.assertEqual((video["content_type"], video["size_bytes"], video["filename"]),
                         ("video/mp4", len(MP4), "mlai-wrapped-2026.mp4"))
        self.assertIn("video.mp4", video["url"])
        self.assertIn("attachment", video["download_url"])
        self.assertIn("poster.jpg", video["poster_url"])
        self.assertAlmostEqual(video["expires_at"], timezone.now() + timedelta(minutes=15), delta=timedelta(minutes=1))

    def test_photo_past_its_deadline_is_not_handed_out_even_before_the_worker_deletes_it(self):
        self.start()
        row = self.row()
        soon = timezone.now() + timedelta(minutes=2)
        WrappedRequest.objects.filter(pk=row.pk).update(selfie_expires_at=soon)
        last = self.call(views.AdminWrappedSelfieView, "get", self.operator, request_id=row.pk)
        self.assertEqual((last.status_code, last.data["expires_at"], self.bucket.signed[-1]["expiration"]),
                         (200, soon, soon))

        WrappedRequest.objects.filter(pk=row.pk).update(selfie_expires_at=timezone.now() - timedelta(seconds=1))
        signed = len(self.bucket.signed)
        late = self.call(views.AdminWrappedSelfieView, "get", self.operator, request_id=row.pk)
        self.assertEqual((late.status_code, late.data["error"]), (404, "selfie_unavailable"))
        self.assertEqual(len(self.bucket.signed), signed)
        self.assertEqual(WrappedEvent.objects.filter(request=row, kind="photo_viewed").count(), 1)
        self.assertEqual(len(self.bucket.names()), 1)
        detail = self.call(views.AdminWrappedDetailView, "get", self.operator, request_id=row.pk).data
        self.assertEqual(detail["request"]["selfie"]["available"], False)
        listed = self.call(views.AdminWrappedListView, "get", self.operator).data["requests"][0]
        self.assertEqual(listed["selfie"]["available"], False)

    def test_upload_links_accept_only_the_declared_file_once(self):
        self.start()
        row = self.row()
        body = {"video": {"size_bytes": 2048, "content_type": "video/mp4"},
                "poster": {"size_bytes": 512, "content_type": "image/jpeg"}}
        begun = self.call(views.AdminWrappedUploadView, "post", self.operator, body, request_id=row.pk).data
        self.assertEqual(begun["video"]["upload_method"], "PUT")
        self.assertEqual(begun["video"]["upload_headers"], {
            "Content-Type": "video/mp4", "x-goog-if-generation-match": "0", "x-goog-content-length-range": "2048,2048",
        })
        self.assertEqual(self.bucket.signed[-1]["headers"]["x-goog-content-length-range"], "512,512")
        for bad in ({}, {**body, "video": {"size_bytes": 2048, "content_type": "video/webm"}},
                    {**body, "video": {"size_bytes": 0, "content_type": "video/mp4"}},
                    {**body, "poster": {"size_bytes": wrapped.MAX_POSTER_BYTES + 1, "content_type": "image/jpeg"}},
                    {**body, "video": {"size_bytes": 2048, "content_type": "video/mp4", "width": "wide"}}):
            response = self.call(views.AdminWrappedUploadView, "post", self.operator, bad, request_id=row.pk)
            self.assertEqual((response.status_code, response.data["error"]), (400, "invalid_request"))

    def test_upload_must_match_what_was_declared(self):
        self.start()
        row = self.row()
        missing = self.call(views.AdminWrappedUploadCompleteView, "post", self.operator, {"upload": "nope"}, request_id=row.pk)
        self.assertEqual((missing.status_code, missing.data["error"]), (409, "upload_incomplete"))
        for kwargs in ({"declared_size": len(MP4) + 1}, {"video": b"x" * len(MP4)}, {"image": b"GIF89a" + b"0" * 64}):
            response = self.upload(row, **kwargs)
            self.assertEqual((response.status_code, response.data["error"]), (409, "upload_incomplete"), kwargs)
        self.assertEqual(self.row().state, "queued")
        self.assertTrue(self.row().selfie)

    def test_replacing_a_ready_video_keeps_the_link_and_retires_the_old_file(self):
        code = self.shared()
        first = self.row().video["key"]
        self.assertEqual(self.upload(self.row(), video=MP4 + b"\x01").status_code, 200)
        row = self.row()
        self.assertEqual((row.share_code, row.video["size_bytes"]), (code, len(MP4) + 1))
        retired = WrappedCleanup.objects.get()
        self.assertTrue(first.startswith(retired.prefix))
        self.assertGreater(retired.due, timezone.now() + timedelta(minutes=20))

    def test_operator_can_take_down_a_ready_video_but_not_requeue_it(self):
        code = self.shared()
        row = self.row()
        requeue = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "queued"}, request_id=row.pk)
        self.assertEqual((requeue.status_code, requeue.data["error"]), (409, "wrong_state"))
        down = self.call(views.AdminWrappedStateView, "post", self.operator,
                         {"state": "failed", "code": "removed_on_request", "message": "We removed this video."},
                         request_id=row.pk)
        self.assertEqual(down.data["request"]["failure"], {"code": "removed_on_request", "message": "We removed this video."})
        self.assertEqual((self.bucket.names(), self.client.get(f"/wrapped/{code}").status_code), ([], 404))
        status = self.status()
        self.assertEqual((status["state"], status["video"], status["share"]["url"]), ("failed", None, None))
        self.assertEqual(status["failure"]["message"], "We removed this video.")
        self.assertEqual(self.start().status_code, 201)
        self.assertEqual((self.row().pk, self.row().attempts, self.snapshot.call_count), (row.pk, 1, 2))

    def test_admin_endpoints_need_an_operator(self):
        self.start()
        row = self.row()
        committee = User.objects.create(email="cal@example.test", slack_id="UCAL")
        PointsAdmin.objects.create(slack_user_id="UCAL", user=committee, role="committee")
        calls = (
            (views.AdminWrappedListView, "get", None, {}),
            (views.AdminWrappedDetailView, "get", None, {"request_id": row.pk}),
            (views.AdminWrappedSelfieView, "get", None, {"request_id": row.pk}),
            (views.AdminWrappedUploadView, "post", {}, {"request_id": row.pk}),
            (views.AdminWrappedUploadCompleteView, "post", {}, {"request_id": row.pk}),
            (views.AdminWrappedStateView, "post", {"state": "failed"}, {"request_id": row.pk}),
        )
        for person in (committee, self.ada):
            for view, method, data, kwargs in calls:
                response = self.call(view, method, person, data, **kwargs)
                self.assertEqual((response.status_code, response.data["error"]), (403, "not_authorised"))
        with patch("community_chat.admin_views.is_mlai_admin_request", return_value=False):
            self.assertEqual(self.call(views.AdminWrappedListView, "get", self.operator).status_code, 403)
        self.assertFalse(WrappedEvent.objects.filter(kind="photo_viewed").exists())
        self.assertEqual(self.row().state, "queued")
        unknown = self.call(views.AdminWrappedDetailView, "get", self.operator, request_id=uuid.uuid4())
        self.assertEqual((unknown.status_code, unknown.data["error"]), (404, "not_found"))

    def test_generated_members_counts_each_owner_once_per_wrapped_year(self):
        def listing(**params):
            return self.call(views.AdminWrappedListView, "get", self.operator, params).data

        self.assertEqual(listing()["generated_members"], 0)
        first = self.ready()
        # An operator replacing the video records a second successful upload.
        self.assertEqual(self.upload(first).status_code, 200)
        self.assertEqual(WrappedEvent.objects.filter(request=first, kind="video_ready").count(), 2)
        self.assertEqual(listing()["generated_members"], 1)
        self.assertEqual(self.call(views.WrappedView, "delete", self.ada).status_code, 200)
        self.assertEqual(listing()["generated_members"], 1)
        self.assertNotEqual(self.ready().pk, first.pk)

        with self.settings(COMMUNITY_CHAT_WRAPPED_AUDIENCE="members"):
            self.assertEqual(self.start(self.bob).status_code, 201)
            self.assertEqual(listing()["generated_members"], 1)
            self.assertEqual(self.upload(self.row(self.bob)).status_code, 200)

        # Count the request year, even if a video finished in a different calendar year.
        previous = WrappedRequest.objects.create(user=self.ada, year=2025, state="withdrawn")
        WrappedEvent.objects.create(request=previous, kind="video_ready")
        page = listing(state="withdrawn", limit=1)
        self.assertEqual((len(page["requests"]), page["generated_members"]), (1, 2))
        self.assertEqual(listing(year=2025)["generated_members"], 1)
        self.assertEqual(listing(year=2024)["generated_members"], 0)
        self.assertNotIn("generated_members", self.status())
        out = io.StringIO()
        call_command("process_wrapped", "--status", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["generated_members_by_year"], {"2025": 1, "2026": 2})

    def test_admin_list_filters_pages_and_counts(self):
        people = [self.ada] + [User.objects.create(email=f"m{n}@example.test", first_name=f"M{n}") for n in range(3)]
        with self.settings(COMMUNITY_CHAT_WRAPPED_AUDIENCE="members"):
            for person in people:
                self.assertEqual(self.start(person).status_code, 201)
        failed = wrapped.set_state(self.operator, self.row(people[3]).pk, state="failed")
        self.assertEqual((failed.selfie, failed.failure_code, len(self.bucket.names())), (None, "could_not_make", 3))
        for bad in ({"state": "ready"}, {"state": ["failed"]}, {"state": "failed", "message": "x" * 301},
                    {"state": "failed", "code": None}, {}):
            response = self.call(views.AdminWrappedStateView, "post", self.operator, bad, request_id=failed.pk)
            self.assertEqual((response.status_code, response.data["error"]), (400, "invalid_request"), bad)
        listing = self.call(views.AdminWrappedListView, "get", self.operator).data
        self.assertEqual(listing["counts"], {"queued": 3, "failed": 1})
        self.assertEqual(listing["generated_members"], 0)
        self.assertEqual([item["name"] for item in listing["requests"]], ["Ada Lovelace", "M0", "M1", "M2"])
        first = listing["requests"][0]
        self.assertEqual((first["profile_id"], first["stats"], first["badges"], first["selfie"]["available"]),
                         (str(self.ada.community_chat_profile_id), STATS, BADGES, True))
        self.assertEqual(first["share"], {"public": False, "views": 0, "invite_clicks": 0, "reports": 0})

        request = APIRequestFactory().get("/x/", {"state": "queued", "limit": 2})
        force_authenticate(request, user=self.operator)
        page = views.AdminWrappedListView.as_view(throttle_classes=[])(request).data
        self.assertEqual([item["name"] for item in page["requests"]], ["Ada Lovelace", "M0"])
        request = APIRequestFactory().get("/x/", {"state": "queued", "limit": 2, "after": page["next_after"]})
        force_authenticate(request, user=self.operator)
        rest = views.AdminWrappedListView.as_view(throttle_classes=[])(request).data
        self.assertEqual(([item["name"] for item in rest["requests"]], rest["next_after"]), (["M1"], None))
        for query in ({"limit": 0}, {"limit": "many"}, {"state": "sideways"}, {"after": str(uuid.uuid4())},
                      {"after": "not-an-id"}, {"year": "soon"}):
            request = APIRequestFactory().get("/x/", query)
            force_authenticate(request, user=self.operator)
            self.assertEqual(views.AdminWrappedListView.as_view(throttle_classes=[])(request).status_code, 400, query)

        detail = self.call(views.AdminWrappedDetailView, "get", self.operator, request_id=self.row(people[3]).pk).data
        self.assertEqual([(event["kind"], event["actor"]) for event in detail["events"]], [
            ("started", "member"), ("photo_deleted", str(self.operator.pk)), ("state_set", str(self.operator.pk)),
        ])

    # ------------------------------------------------------------- sharing

    def test_sharing_creates_a_public_page_with_preview_tags(self):
        code = self.shared()
        self.assertRegex(code, r"^[A-Za-z0-9_-]{16}$")
        status = self.status()
        self.assertEqual(status["share"], {
            "public": True, "url": f"https://chat.example.test/wrapped/{code}",
            "caption": "The people who made my year at MLAI 💛 Here’s my 2026 in photos. #MLAIWrapped",
        })
        again = self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        self.assertEqual(again.data["share"]["url"], status["share"]["url"])

        for path in (f"/wrapped/{code}", f"/wrapped/{code}/"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        base = f"https://chat.example.test/wrapped/{code}"
        for tag in (
            '<meta name="robots" content="noindex, nofollow">',
            '<meta property="og:title" content="Ada&#x27;s MLAI Wrapped 2026">',
            '<meta property="og:type" content="video.other">',
            f'<meta property="og:url" content="{base}">',
            f'<meta property="og:image" content="{base}/poster.jpg">',
            '<meta property="og:image:width" content="1200">',
            '<meta property="og:image:height" content="630">',
            f'<meta property="og:video" content="{base}/video.mp4">',
            '<meta property="og:video:type" content="video/mp4">',
            '<meta property="og:video:width" content="1920">',
            '<meta name="twitter:card" content="summary_large_image">',
            f'<meta name="twitter:image" content="{base}/poster.jpg">',
            f'href="{base}/make">Make your own MLAI Wrapped</a>',
            f'href="{base}/report">Report this video</a>',
        ):
            self.assertIn(tag, html)
        self.assertNotIn("twitter:player", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("Lovelace", html)
        self.assertNotIn("storage.example.test", html)
        self.assertIn("frame-ancestors 'none'", page["Content-Security-Policy"])
        self.assertEqual((page["X-Robots-Tag"], page["Cache-Control"]), ("noindex, nofollow", "no-store"))

        image = self.client.get(f"/wrapped/{code}/poster.jpg")
        self.assertEqual((image.status_code, image["Content-Type"], image.content), (200, "image/jpeg", poster()))
        self.assertEqual(image["Cache-Control"], "no-store")
        video = self.client.get(f"/wrapped/{code}/video.mp4")
        self.assertEqual(video.status_code, 302)
        self.assertIn(self.row().video["key"], video["Location"])
        self.assertAlmostEqual(self.bucket.signed[-1]["expiration"], timezone.now() + timedelta(minutes=15),
                               delta=timedelta(minutes=1))
        self.assertEqual(self.client.get("/wrapped/share.css")["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual(self.row().share_views, 2)

    def test_turning_sharing_off_kills_the_link_and_on_again_makes_a_new_one(self):
        code = self.shared()
        off = self.call(views.WrappedShareView, "post", self.ada, {"public": False})
        self.assertEqual(off.data["share"]["url"], None)
        for suffix in ("", "/poster.jpg", "/video.mp4", "/embed", "/make", "/report"):
            self.assertEqual(self.client.get(f"/wrapped/{code}{suffix}").status_code, 404, suffix)
        self.assertEqual(self.client.post(f"/wrapped/{code}/report").status_code, 404)
        self.assertEqual(self.client.get("/wrapped/not-a-real-code1").status_code, 404)
        on = self.call(views.WrappedShareView, "post", self.ada, {"public": True})
        self.assertNotEqual(on.data["share"]["url"].rsplit("/", 1)[1], code)
        for value in (1, 0, "yes", "true", None):
            bad = self.call(views.WrappedShareView, "post", self.ada, {"public": value})
            self.assertEqual(bad.status_code, 400)
        self.assertEqual((bad.status_code, bad.data["error"]), (400, "invalid_request"))
        self.assertEqual(
            list(WrappedEvent.objects.filter(kind__startswith="share").order_by("pk").values_list("kind", flat=True)),
            ["share_on", "share_off", "share_on"])

    @override_settings(COMMUNITY_CHAT_WRAPPED_X_PLAYER_CARD_ENABLED=True)
    def test_player_card_tags_are_opt_in(self):
        code = self.shared()
        html = self.client.get(f"/wrapped/{code}").content.decode()
        base = f"https://chat.example.test/wrapped/{code}"
        for tag in ('<meta name="twitter:card" content="player">',
                    f'<meta name="twitter:player" content="{base}/embed">',
                    '<meta name="twitter:player:width" content="1920">',
                    f'<meta name="twitter:player:stream" content="{base}/video.mp4">'):
            self.assertIn(tag, html)
        self.assertNotIn("summary_large_image", html)
        embed = self.client.get(f"/wrapped/{code}/embed")
        self.assertEqual(embed.status_code, 200)
        self.assertNotIn("X-Frame-Options", embed)
        self.assertNotIn("frame-ancestors", embed["Content-Security-Policy"])
        self.assertEqual(self.client.get(f"/wrapped/{code}")["X-Frame-Options"], "DENY")

    def test_invitation_presses_and_reports_are_counted_and_alert_once_an_hour(self):
        code = self.shared()
        self.slack.reset_mock()
        invite = self.client.get(f"/wrapped/{code}/make")
        self.assertEqual((invite.status_code, invite["Location"]), (302, "https://mlai.example.test/community"))
        form = self.client.get(f"/wrapped/{code}/report")
        self.assertContains(form, '<form method="post"')
        self.slack.assert_not_called()

        sent = self.client.post(f"/wrapped/{code}/report")
        self.assertContains(sent, "The MLAI team has been told")
        self.assertIn("reported Ada Lovelace's shared MLAI Wrapped", self.slack.call_args.args[1])
        self.client.post(f"/wrapped/{code}/report")  # same visitor again within the hour
        self.client.post(f"/wrapped/{code}/report", REMOTE_ADDR="203.0.113.9")
        row = self.row()
        self.assertEqual((row.invite_clicks, row.reports, self.slack.call_count), (1, 2, 1))
        self.assertEqual(self.call(views.AdminWrappedListView, "get", self.operator).data["requests"][0]["share"],
                         {"public": True, "views": 0, "invite_clicks": 1, "reports": 2})
        WrappedRequest.objects.filter(pk=row.pk).update(report_alerted_at=timezone.now() - timedelta(hours=2))
        self.client.post(f"/wrapped/{code}/report", REMOTE_ADDR="203.0.113.10")
        self.assertEqual(self.slack.call_count, 2)

    def test_a_report_is_alerted_even_while_an_earlier_alert_is_still_owed(self):
        self.slack.return_value = (False, None)
        code = self.shared()
        self.assertEqual(self.row().alert_due, "new")
        self.slack.return_value = (True, "3.0")
        self.slack.reset_mock()
        self.client.post(f"/wrapped/{code}/report")
        self.assertEqual(self.slack.call_count, 1)
        self.assertIn("reported Ada Lovelace's shared MLAI Wrapped", self.slack.call_args.args[1])
        self.assertEqual((self.row().alert_due, wrapped.tick()["alerts"], self.slack.call_count), ("", 0, 1))

    # ---------------------------------------------------------- withdrawal

    def test_withdrawal_deletes_media_and_the_link_and_allows_a_fresh_start(self):
        self.start(consent_pixel_character="true")
        self.upload(self.row())
        code = self.call(views.WrappedShareView, "post", self.ada, {"public": True}).data["share"]["url"].rsplit("/", 1)[1]
        first = self.row()

        response = self.call(views.WrappedView, "delete", self.ada)
        self.assertEqual(response.status_code, 200)
        body = response.data
        self.assertEqual((body["state"], body["name"], body["stats"], body["badges"], body["video"]),
                         ("withdrawn", "", [], [], None))
        self.assertEqual((body["share"]["public"], body["share"]["url"], body["available"]), (False, None, False))
        self.assertEqual((self.bucket.names(), WrappedCleanup.objects.count()), ([], 0))
        self.assertEqual(self.client.get(f"/wrapped/{code}").status_code, 404)
        gone = WrappedRequest.objects.get(pk=first.pk)
        self.assertEqual((gone.selfie, gone.video, gone.poster, gone.stats, gone.share_code, gone.display_name),
                         (None, None, None, None, None, ""))
        latest = {
            purpose: CommunityMemberConsent.objects.filter(user=self.ada, purpose=purpose).order_by("-pk").first().granted
            for purpose in ("wrapped_photo_match", "wrapped_pixel_character")
        }
        self.assertEqual(latest, {"wrapped_photo_match": False, "wrapped_pixel_character": False})
        self.assertEqual(self.call(views.WrappedView, "delete", self.ada).data["state"], "withdrawn")
        self.assertEqual(self.call(views.WrappedView, "delete", self.bob).data["state"], "none")

        self.assertEqual(self.start().status_code, 201)
        second = self.row()
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual((second.state, second.attempts, WrappedRequest.objects.filter(user=self.ada).count()),
                         ("queued", 1, 2))
        self.assertEqual(CommunityMemberConsent.objects.filter(user=self.ada, purpose="wrapped_photo_match").count(), 3)

    def test_withdrawal_still_works_after_the_switch_is_turned_off(self):
        code = self.shared()
        with self.settings(COMMUNITY_CHAT_WRAPPED_ENABLED=False):
            self.assertEqual(self.client.get(f"/wrapped/{code}").status_code, 200)
            self.assertEqual(self.call(views.WrappedView, "delete", self.ada).data["state"], "withdrawn")
            self.assertEqual((self.bucket.names(), self.client.get(f"/wrapped/{code}").status_code), ([], 404))

    def test_sharing_can_be_turned_off_but_not_on_while_the_switch_is_off_or_the_member_left_the_rollout(self):
        self.ready()
        for closed in ({"COMMUNITY_CHAT_WRAPPED_ENABLED": False},
                       {"COMMUNITY_CHAT_WRAPPED_ENABLED": False, "COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS": ""}):
            on = self.call(views.WrappedShareView, "post", self.ada, {"public": True})
            code = on.data["share"]["url"].rsplit("/", 1)[1]
            with self.settings(**closed):
                status = self.status()
                self.assertEqual((status["available"], status["state"], status["share"]["public"]), (False, "ready", True))
                self.assertTrue(status["video"]["url"])
                off = self.call(views.WrappedShareView, "post", self.ada, {"public": False})
                self.assertEqual((off.status_code, off.data["share"]["public"], off.data["share"]["url"]), (200, False, None))
                self.assertEqual(self.client.get(f"/wrapped/{code}").status_code, 404)
                refused = self.call(views.WrappedShareView, "post", self.ada, {"public": True})
                self.assertEqual((refused.status_code, refused.data["error"]), (404, "wrapped_unavailable"))
                self.assertEqual(self.start().status_code, 404)
                self.assertIsNone(self.row().share_code)

    def test_last_years_wrapped_can_be_unshared_and_deleted_after_the_year_moves_on(self):
        code = self.shared()
        old = self.row()
        with self.settings(COMMUNITY_CHAT_WRAPPED_YEAR=2027):
            self.assertEqual(self.client.get(f"/wrapped/{code}").status_code, 200)
            status = self.status()
            self.assertEqual((status["state"], status["year"], status["share"]["url"]),
                             ("ready", 2026, f"https://chat.example.test/wrapped/{code}"))
            self.assertEqual(status["video"]["filename"], "mlai-wrapped-2026.mp4")
            on = self.call(views.WrappedShareView, "post", self.ada, {"public": True})
            self.assertEqual((on.status_code, on.data["error"], on.data["state"]), (409, "wrong_state", "none"))
            off = self.call(views.WrappedShareView, "post", self.ada, {"public": False})
            self.assertEqual((off.status_code, off.data["year"], off.data["share"]["public"]), (200, 2026, False))
            self.assertEqual(self.client.get(f"/wrapped/{code}").status_code, 404)

            started = self.start()
            self.assertEqual((started.status_code, started.data["state"], started.data["year"]), (201, "queued", 2027))
            new = self.row()
            self.assertEqual((new.year, WrappedRequest.objects.get(pk=old.pk).state), (2027, "ready"))
            self.assertEqual(self.status()["year"], 2027)

            first = self.call(views.WrappedView, "delete", self.ada)
            self.assertEqual((first.data["state"], WrappedRequest.objects.get(pk=new.pk).state), ("withdrawn", "withdrawn"))
            self.assertEqual((self.status()["state"], self.status()["year"]), ("ready", 2026))
            self.assertEqual(len(self.bucket.names(f"wrapped/{old.pk}/")), 2)
            second = self.call(views.WrappedView, "delete", self.ada)
            self.assertEqual((second.data["state"], WrappedRequest.objects.get(pk=old.pk).state), ("withdrawn", "withdrawn"))
            self.assertEqual((self.bucket.names(), self.status()["state"]), ([], "withdrawn"))

    def test_last_years_wrapped_can_be_deleted_while_the_switch_is_off_and_the_member_is_outside_the_rollout(self):
        code = self.shared()
        with self.settings(COMMUNITY_CHAT_WRAPPED_YEAR=2027, COMMUNITY_CHAT_WRAPPED_ENABLED=False,
                           COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS=""):
            self.assertEqual((self.status()["available"], self.status()["state"]), (False, "ready"))
            self.assertEqual(self.call(views.WrappedView, "delete", self.ada).data["state"], "withdrawn")
            self.assertEqual((self.bucket.names(), self.client.get(f"/wrapped/{code}").status_code), ([], 404))
            self.assertEqual(self.status()["state"], "none")

    def test_an_upload_finished_after_withdrawal_is_refused_and_cleaned_up(self):
        self.start()
        row = self.row()
        body = {"video": {"size_bytes": len(MP4), "content_type": "video/mp4"},
                "poster": {"size_bytes": len(poster()), "content_type": "image/jpeg"}}
        begun = self.call(views.AdminWrappedUploadView, "post", self.operator, body, request_id=row.pk).data
        pending = WrappedRequest.objects.get(pk=row.pk).upload
        self.call(views.WrappedView, "delete", self.ada)
        self.bucket.put(pending["video"]["key"], MP4, "video/mp4")
        self.bucket.put(pending["poster"]["key"], poster(), "image/jpeg")
        late = self.call(views.AdminWrappedUploadCompleteView, "post", self.operator,
                         {"upload": begun["upload"]}, request_id=row.pk)
        self.assertEqual(late.status_code, 409)
        self.assertEqual(self.call(views.AdminWrappedUploadView, "post", self.operator, body, request_id=row.pk).status_code, 409)
        WrappedCleanup.objects.update(due=timezone.now())
        wrapped.tick()
        self.assertEqual((self.bucket.names(), WrappedCleanup.objects.count()), ([], 0))

    # -------------------------------------------------------------- worker

    def test_photo_is_deleted_at_its_deadline_and_the_member_is_asked_again(self):
        self.start()
        waiting = self.row()
        with self.settings(COMMUNITY_CHAT_WRAPPED_AUDIENCE="members"):
            self.start(self.bob)
        making = self.row(self.bob)
        wrapped.set_state(self.operator, making.pk, state="making")
        self.assertEqual(wrapped.tick()["photos_expired"], 0)
        self.assertEqual(len(self.bucket.names()), 2)

        WrappedRequest.objects.update(selfie_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(wrapped.tick()["photos_expired"], 2)
        self.assertEqual((self.bucket.names(), WrappedCleanup.objects.count()), ([], 0))
        waiting.refresh_from_db()
        making.refresh_from_db()
        self.assertEqual((waiting.state, waiting.failure_code, waiting.selfie), ("needs_photo", "photo_expired", None))
        self.assertEqual((making.state, making.selfie), ("making", None))
        status = self.status()
        self.assertEqual(status["failure"]["code"], "photo_expired")
        self.assertIn("upload expired", status["failure"]["message"])
        self.assertEqual(status["state"], "needs_attention")
        self.assertTrue(status["available"])
        self.assertTrue(WrappedEvent.objects.filter(request=waiting, kind="photo_deleted", detail__reason="deadline").exists())

        # A photo deleted at its deadline was never judged, so sending it again is not a failed try.
        WrappedRequest.objects.filter(pk=waiting.pk).update(attempts=wrapped.MAX_ATTEMPTS)
        self.assertEqual(self.start().status_code, 201)
        waiting.refresh_from_db()
        self.assertEqual((waiting.state, waiting.attempts, waiting.failure_code), ("queued", wrapped.MAX_ATTEMPTS, ""))

    def test_a_failed_alert_and_snapshot_are_retried_by_the_worker(self):
        self.slack.return_value = (False, None)
        self.snapshot.side_effect = RuntimeError("roster unavailable")
        self.assertEqual(self.start().status_code, 201)
        row = self.row()
        self.assertEqual((row.alert_due, row.stats, row.snapshot_at), ("new", None, None))
        self.assertEqual(self.call(views.AdminWrappedListView, "get", self.operator).data["requests"][0]["stats"], None)
        self.assertEqual(wrapped.worker_status()["alerts_owed"], 1)

        self.slack.return_value = (True, "2.0")
        self.snapshot.side_effect = None
        counts = wrapped.tick()
        self.assertEqual((counts["alerts"], counts["snapshots"]), (1, 1))
        row.refresh_from_db()
        self.assertEqual((row.alert_due, row.stats, row.badges), ("", STATS, BADGES))
        self.assertEqual(wrapped.tick(), {"alerts": 0, "snapshots": 0, "photos_expired": 0, "photos_sent": 0,
                                          "shows_read": 0, "cuts_read": 0, "prefixes_cleaned": 0})

    def test_without_a_channel_the_alert_stays_owed_until_one_is_set(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL=""):
            self.assertEqual(self.start().status_code, 201)
            self.assertEqual(wrapped.tick()["alerts"], 0)
            self.slack.assert_not_called()
            self.assertEqual((self.row().alert_due, wrapped.worker_status()["alerts_owed"]), ("new", 1))
            status = self.status()
            self.assertEqual(status["state"], "needs_attention")
            self.assertIn("waiting for manual review", status["progress_label"])
            self.assertEqual(self.row().state, "queued")
        self.assertEqual(wrapped.tick()["alerts"], 1)
        channel, text = self.slack.call_args.args
        self.assertEqual(channel, "CWRAPPED")
        self.assertIn("New MLAI Wrapped 2026 request from Ada Lovelace", text)
        self.assertEqual((self.row().alert_due, self.slack.call_count), ("", 1))
        self.assertEqual(self.status()["state"], "queued")

    def test_storage_cleanup_is_retried_until_it_is_verified(self):
        self.ready()
        self.bucket.fail_deletes = True
        self.call(views.WrappedView, "delete", self.ada)
        self.assertEqual(len(self.bucket.names()), 2)
        job = WrappedCleanup.objects.get()
        self.assertGreater(job.due, timezone.now())
        self.assertEqual(self.status()["state"], "withdrawn")
        waiting = wrapped.worker_status()
        self.assertEqual((waiting["holding_media"], waiting["photos_past_deadline"], waiting["cleanup_due"],
                          waiting["cleanup_pending"]), (0, 0, 0, 1))
        self.bucket.fail_deletes = False
        self.assertEqual(wrapped.tick()["prefixes_cleaned"], 0)
        WrappedCleanup.objects.update(due=timezone.now())
        self.assertEqual(wrapped.tick()["prefixes_cleaned"], 1)
        self.assertEqual((self.bucket.names(), WrappedCleanup.objects.count()), ([], 0))
        self.assertEqual(wrapped.worker_status()["cleanup_pending"], 0)

    def test_deleting_the_account_removes_its_media_without_the_worker(self):
        self.ready()
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        self.assertEqual((WrappedRequest.objects.count(), self.bucket.names(), WrappedCleanup.objects.count()),
                         (0, [], 0))

    def test_media_of_a_deleted_request_is_left_to_the_worker_when_storage_is_down(self):
        self.ready()
        row = self.row()
        self.bucket.fail_deletes = True
        with self.captureOnCommitCallbacks(execute=True):
            WrappedRequest.objects.filter(user=self.ada).delete()
        self.assertEqual(WrappedCleanup.objects.get().prefix, f"wrapped/{row.pk}/")
        self.assertEqual(len(self.bucket.names()), 2)
        self.bucket.fail_deletes = False
        WrappedCleanup.objects.update(due=timezone.now())
        out = io.StringIO()
        call_command("process_wrapped", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["prefixes_cleaned"], 1)
        self.assertEqual((self.bucket.names(), WrappedCleanup.objects.count()), ([], 0))
        out = io.StringIO()
        call_command("process_wrapped", "--status", stdout=out)
        self.assertEqual(json.loads(out.getvalue()), {
            "states": {}, "generated_members_by_year": {"2026": 0},
            "alerts_owed": 0, "snapshots_missing": 0, "holding_media": 0,
            "photos_past_deadline": 0, "cleanup_due": 0, "cleanup_pending": 0,
            "shows_live": 0, "shows_due": 0, "photos_to_send": 0, "shows_to_withdraw": 0,
            "people_waiting_for_a_person": 0, "people_in_progress": 0, "people_due": 0, "wrapped_to_delete": 0,
        })

    def test_worker_status_counts_requests_that_still_hold_media(self):
        self.assertEqual(wrapped.worker_status()["holding_media"], 0)
        self.assertEqual(self.start().status_code, 201)
        self.assertEqual(wrapped.worker_status()["holding_media"], 1)
        self.upload(self.row())
        status = wrapped.worker_status()
        self.assertEqual((status["holding_media"], status["photos_past_deadline"], status["cleanup_due"]), (1, 0, 0))
        self.call(views.WrappedView, "delete", self.ada)
        self.assertEqual(wrapped.worker_status()["holding_media"], 0)

    def test_storage_failure_answers_503_and_leaves_no_request(self):
        with patch.object(wrapped_storage, "get_storage_bucket", side_effect=OSError("down")):
            response = self.start()
        self.assertEqual((response.status_code, response.data["error"]), (503, "storage_unavailable"))
        self.assertEqual(WrappedRequest.objects.count(), 0)
        self.assertEqual(self.start().status_code, 201)
