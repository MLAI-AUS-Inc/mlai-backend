"""No database, production media, external network or camera required."""

import json
import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import wrapped, wrapped_attendance as access, wrapped_capture as capture
from community_chat import wrapped_media_intel as maker, wrapped_views as views, wrapped_vision as vision
from community_chat.wrapped_models import MEDIA_INTEL, WrappedRequest
from core import observability
from core.middleware import safe_request_path
from .wrapped_fixtures import ASSETS, MI_SETTINGS, PERSON_A, PERSON_B, FakeMediaIntel, photo

NOW = datetime(2026, 5, 8, 12, tzinfo=timezone.utc)
ELIGIBLE = {("hack night", "2026-05")}
CHOICES = {"consent_version": wrapped.CONSENT_VERSION}


@override_settings(DEFAULT_BACKEND_URL="https://api.example.test", COMMUNITY_CHAT_WRAPPED_YEAR=2026,
                   COMMUNITY_CHAT_WRAPPED_ENABLED=True, COMMUNITY_CHAT_WRAPPED_AUDIENCE="members")
class GrantTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=18, is_authenticated=True, first_name="Ada")
        self.session = SimpleNamespace(pk="s", user_id=18, user=self.user, client_id="web", platform="web")
        self.enterContext(patch.object(wrapped, "current", return_value=None))
        self.enterContext(patch.object(wrapped, "display_name", return_value="Ada"))
        self.enterContext(patch.object(capture, "enabled", return_value=True))
        self.events = self.enterContext(patch.object(access, "year_events", return_value=ELIGIBLE))
        sessions = self.enterContext(patch.object(capture.CommunityChatAccountSession.objects, "select_related"))
        sessions.return_value.filter.return_value.first.return_value = self.session
        self.valid = self.enterContext(patch.object(capture.account_sessions, "_valid_session", return_value=True))
        self.enterContext(patch.object(capture.account_sessions, "_validate_device_owner"))
        self.enterContext(patch.object(capture, "has_community_access", return_value=True))
        self.start = self.enterContext(patch.object(wrapped, "start"))
        self.addCleanup(capture.revoke, self.user.pk)

    def call(self, view, data, fmt="json"):
        request = APIRequestFactory().post("/wrapped/", data, format=fmt)
        force_authenticate(request, user=self.user, token=self.session)
        return view.as_view(throttle_classes=[])(request)

    def post(self, payload, origin="https://api.example.test"):
        request = RequestFactory().post(reverse("wrapped_camera_step"), payload, content_type="application/json",
                                        HTTP_ORIGIN=origin)
        return capture.step(request)

    def issue(self):
        response = self.call(views.WrappedCaptureView, CHOICES)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertRegex(response.data["url"],
                         r"^https://api\.example\.test/api/v1/community-chat/wrapped/camera/#[A-Za-z0-9_-]{43}$")
        return response.data["url"].split("#")[-1]

    def complete(self):
        ticket = self.issue()
        challenge = json.loads(self.post({"ticket": ticket}).content)
        self.assertEqual((challenge["member"], challenge["consent_version"]), ("Ada", "wrapped-au-3"))
        self.assertNotIn("character", challenge)
        cache.set(capture._key(ticket) + ":prompt", time.time() - 2, 30)
        return {"ticket": ticket, "proof": challenge["proof"], "consent": True,
                "frames": ["unused"] * (3 + 2 * challenge["blinks"])}

    def test_raw_images_and_extra_keys_are_never_accepted(self):
        self.assertEqual(self.call(views.WrappedStartView, {"photo": "x"}, "multipart").status_code, 410)
        self.assertEqual(self.call(views.WrappedCaptureView, {**CHOICES, "photo": "x"}).status_code, 400)
        for change in ({"consent_photo_match": False}, {"consent_pixel_character": "true"},
                       {"consent_version": "wrapped-2026-pilot-1"}):
            self.assertGreaterEqual(self.call(views.WrappedCaptureView, {**CHOICES, **change}).status_code, 400)
        self.start.assert_not_called()

    def test_the_earlier_check_in_only_wording_asks_for_a_refresh(self):
        response = self.call(views.WrappedCaptureView, {"consent_version": "wrapped-au-2"})
        self.assertEqual((response.status_code, response.data["error"]), (409, "consent_version_changed"))
        self.assertNotIn("url", response.data)

    def test_explicit_cancellation_revokes_the_outstanding_check(self):
        data = self.complete()
        request = APIRequestFactory().delete("/wrapped/capture/")
        force_authenticate(request, user=self.user, token=self.session)
        result = views.WrappedCaptureView.as_view(throttle_classes=[])(request)
        self.assertEqual(result.status_code, 204)
        self.assertEqual(self.post(data).status_code, 400)
        self.start.assert_not_called()

    def test_expired_and_superseded_tickets_are_rejected(self):
        ticket = self.issue()
        with patch.object(capture.time, "time", return_value=time.time() + 301):
            self.assertEqual(self.post({"ticket": ticket}).status_code, 400)
        data = self.complete()
        with patch.object(wrapped, "current", return_value=WrappedRequest(state="withdrawn")):
            self.assertEqual(self.post(data).status_code, 400)
        self.start.assert_not_called()

    @override_settings(COMMUNITY_CHAT_WRAPPED_ENABLED=False)
    def test_closed_rollout_is_unavailable(self):
        response = self.call(views.WrappedCaptureView, CHOICES)
        self.assertEqual((response.status_code, response.data["error"]), (404, "wrapped_unavailable"))

    def test_camera_outage_does_not_suggest_a_missing_checkin(self):
        with patch.object(capture, "enabled", return_value=False):
            response = self.call(views.WrappedCaptureView, CHOICES)
        self.assertEqual((response.status_code, response.data["error"]), (503, "capture_unavailable"))
        self.assertIn("try again later", response.data["detail"])
        self.assertNotIn("url", response.data)

    def test_camera_disabled_after_opening_never_verifies_a_burst(self):
        data = self.complete()
        with patch.object(capture, "enabled", return_value=False), patch.object(capture, "_verify") as verify:
            self.assertEqual(self.post(data, origin="https://other.example.test").status_code, 400)
            response = self.post(data)
        self.assertEqual((response.status_code, json.loads(response.content)["error"]), (503, "check_unavailable"))
        verify.assert_not_called()
        self.start.assert_not_called()

    def test_home_offer_needs_no_checkin_and_no_bucket(self):
        self.assertTrue(wrapped.status(self.user, load=False)["seasonal"])
        self.assertTrue(wrapped.status(self.user, load=False)["available"])
        # Finished videos stay in media-intel, so no Google bucket is set up or asked about.
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET=""), \
                patch.object(capture.wrapped.store, "get_storage_bucket", side_effect=AssertionError("no bucket")):
            self.issue()
        # Start eligibility never looks for an event check-in.
        self.events.return_value = set()
        status = wrapped.status(self.user, load=False)
        self.assertTrue(status["seasonal"] and status["photo"]["live_capture"])
        self.issue()
        self.events.assert_not_called()

    def test_only_the_verified_image_can_start_once(self):
        data = self.complete()
        checked = []
        self.start.side_effect = lambda *args, **kwargs: checked.append(kwargs["photo"].read())
        with patch.object(capture.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout=photo())) as verifier:
            response = self.post(data)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(response.content), {"complete": True, "close_tab": True})
            self.assertEqual(self.post(data).status_code, 400)
            self.assertEqual(verifier.call_count, 1)
        self.assertEqual(checked, [photo()])
        self.assertTrue(self.start.call_args.kwargs["photo"].closed)
        self.assertNotIn("pixel_character", self.start.call_args.kwargs)
        self.start.assert_called_once()

    def test_dispose_verified_photo_if_consent_is_revoked_during_verification(self):
        data = self.complete()
        frame = capture.SimpleUploadedFile("frame.jpg", photo(), "image/jpeg")

        def revoke(*args):
            capture.revoke(self.user.pk)
            return frame

        with patch.object(capture, "_verify", side_effect=revoke):
            self.assertEqual(self.post(data).status_code, 400)
        self.assertTrue(frame.closed)
        self.start.assert_not_called()

    def test_replaced_or_revoked_grant_fails(self):
        old = self.complete()
        new = self.complete()
        self.assertEqual(self.post(old).status_code, 400)
        self.valid.return_value = False
        self.assertEqual(self.post(new).status_code, 400)
        self.start.assert_not_called()

    def test_disallow_substitution_missing_consent_bad_origin_and_unverified_motion(self):
        data = self.complete()
        with patch.object(capture, "_verify", return_value=None) as verify:
            for change in ({"photo": "extra"}, {"consent": False}, {"proof": "unrelated"}):
                self.assertEqual(self.post({**data, **change}).status_code, 400)
            self.assertEqual(self.post(data, "https://wrong.test").status_code, 400)
            verify.assert_not_called()
            self.assertEqual(self.post(data).status_code, 400)
            self.assertEqual(self.post(data).status_code, 400)
            verify.assert_called_once()
        self.start.assert_not_called()

    def test_no_share_tokens_in_service_logs_or_wrapped_events_in_error_tracker(self):
        path = "/wrapped/abcdefghijklmnop/video.mp4"
        request = RequestFactory().get(path)
        self.assertEqual(safe_request_path(request), "/wrapped/<redacted>")
        with self.assertLogs("django.request", level="WARNING") as output:
            logging.getLogger("django.request").warning(
                "Not Found: %s", path, extra={"request": request, "status_code": 404})
        self.assertNotIn(path, output.output[0])
        self.assertIn("404", output.output[0])
        for target in (path, reverse("community_chat_wrapped"), reverse("wrapped_capture"),
                       "/api/v1/community-chat/admin/wrapped/"):
            event = {"request": {"url": "https://api.example.test" + target}}
            self.assertIsNone(observability._before_send(event, None))
            self.assertIsNone(observability._before_send_transaction(event, None))
        self.assertIsNone(observability._before_send({"logger": "community_chat.wrapped_media_intel"}, None))

    def test_camera_is_private(self):
        response = self.client.get(reverse("wrapped_camera"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "wrapped-camera")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("camera=(self)", response["Permissions-Policy"])
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        event = {"request": {"url": "https://api.example.test" + reverse("wrapped_camera_step")}}
        self.assertIsNone(observability._before_send(event, None))
        self.assertIsNone(observability._before_send_transaction(event, None))


class VerificationTests(SimpleTestCase):
    def test_requires_exact_order_direction_and_blink_count(self):
        centre, turn, blink = (0, True, False), (.21, True, False), (0, False, True)
        frames = [centre, turn, centre, blink, centre]
        vision.verify_motion(frames, "left", 1)
        vision.verify_motion(frames + [blink, centre], "left", 2)
        for bad, target, count in ((frames, "right", 1), (frames, "left", 2),
                                   ([centre] * 5, "left", 1), (frames[:3]+[centre, blink], "left", 1)):
            with self.assertRaises(vision.Rejected):
                vision.verify_motion(bad, target, count)

    def test_roll_cannot_stand_in_for_either_turn_on_a_rectangular_frame(self):
        eyes = [SimpleNamespace(category_name="eyeBlink" + side, score=.05) for side in ("Left", "Right")]
        # Same tilted landscape and portrait fixtures as test_face_motion.mjs.
        for size, dx, dy, x, y in [((640, 360), .18, .08, .4775, .62), ((360, 640), .16, .045, .46, .505)]:
            points = {33: SimpleNamespace(x=.5-dx/2, y=.46-dy/2), 263: SimpleNamespace(x=.5+dx/2, y=.46+dy/2)}
            result = SimpleNamespace(face_landmarks=[points], face_blendshapes=[eyes])
            for yaw in (0, -.19, .19):
                points[1] = SimpleNamespace(x=x+yaw*dx, y=y+yaw*dy)
                self.assertAlmostEqual(vision.measure(result, size)[0], yaw)
            points[1].y = -.01
            with self.assertRaises(vision.Rejected):
                vision.measure(result, size)
            points[1].y = y
            result.face_blendshapes = [eyes[:1]]
            with self.assertRaises(vision.Rejected):
                vision.measure(result, size)

    def test_continuity_rejects_unrelated_faces_and_invalid_scores_in_any_frame(self):
        for index in range(7):
            for mismatch in (.1, float("nan")):
                vectors = [1] * 7
                vectors[index] = 2
                with self.assertRaises(vision.Rejected):
                    vision.verify_continuity(vectors, lambda a, b: .75 if a == b else mismatch)
        vision.verify_continuity([1] * 7, lambda a, b: .75)

    def test_rejects_zero_or_multiple_faces_and_oversized_data(self):
        for points in ([], [[], []]):
            with self.assertRaises(vision.Rejected):
                vision.measure(SimpleNamespace(face_landmarks=points), (640, 480))
        with self.assertRaises(vision.Rejected):
            vision.decode("x" * (vision.MAX_JPEG * 2))


class ScopeTests(SimpleTestCase):
    def setUp(self):
        self.row = WrappedRequest(maker=MEDIA_INTEL, user_id=1, year=2026, state="matching",
                                  consent_version=wrapped.CONSENT_VERSION, show_id=PERSON_B)
        self.row._state.fields_cache["user"] = SimpleNamespace(pk=1)
        self.access = self.enterContext(patch.object(access, "year_events", return_value=ELIGIBLE))
        self.enterContext(patch.object(wrapped, "_event"))
        self.candidates = {"show_id": PERSON_B, "state": "confirm", "candidates": [
            {"person_id": PERSON_A, "band": "strong"}, {"person_id": PERSON_B, "band": "possible"}]}
        self.review = {"show_id": PERSON_B, "state": "review", "people": [PERSON_A], "events": [
            {"title": title, "date": "2026-05", "photos": [{"asset_id": asset, "url": "private"}]}
            for title, asset in zip(["Hack Night", "Unrelated"], ASSETS)]}

    @override_settings(**MI_SETTINGS)
    def test_match_makes_a_private_stock_video_without_a_gallery(self):
        provider = FakeMediaIntel()
        for patcher in provider.patches(maker.mi):
            self.enterContext(patcher)
        self.access.return_value = {("hack night", "2026-03")}
        query = maker.mi.send_photo(photo(), "image/jpeg")
        view = maker.mi.start_show(query, **maker.show_request(self.row))
        self.row.show_id = view["show_id"]
        self.assertEqual(maker._protected(self.row, view, NOW), "queued")
        self.assertEqual(provider.shows[view["show_id"]]["character"], "stock")
        self.assertEqual(provider.shows[view["show_id"]]["removed"], [])
        self.assertEqual(self.row.show["approved"], [{"event": "hack night", "date": "2026-03"}])
        self.assertFalse(maker.member_view(self.row)[0]["photos"])
        provider.advance(self.row.show_id, "ready")
        self.assertEqual(maker._protected(self.row, maker.mi.get_show(self.row.show_id), NOW), "ready")

    def test_month_collision_is_never_guessed(self):
        events = [(1, "Hack Night", NOW, ""), (2, " hack  night ", NOW.replace(day=10), "")]
        self.assertEqual(access.event_labels(events), {("hack night", "2026-05-08"), ("hack night", "2026-05-10")})
        self.assertFalse(access.event_labels([]))

    def test_removals_are_verified_before_render_and_only_event_labels_remain(self):
        allowed = {**self.review, "events": self.review["events"][:1]}
        queued = {"show_id": PERSON_B, "state": "queued"}
        with patch.object(maker.mi, "confirm_show", side_effect=[self.review, allowed, queued]) as send, \
                patch.object(maker.mi, "get_show", return_value=allowed):
            self.assertEqual(maker._protected(self.row, self.candidates, NOW), "queued")
        self.assertEqual([c.kwargs for c in send.call_args_list], [
            {"person_ids": [PERSON_A]}, {"remove_asset_ids": [ASSETS[1]]},
            {"start": True, "stock_character": True},
        ])
        for secret in (ASSETS[0], ASSETS[1], PERSON_A, "private", "Unrelated"):
            self.assertNotIn(secret, json.dumps(self.row.show))
        # The approved labels are not rechecked against attendance or the event list before delivery.
        self.access.return_value = set()
        self.assertEqual(maker._protected(self.row, {"show_id": PERSON_B, "state": "ready"}, NOW), "ready")

    def test_earlier_wording_only_uses_photos_from_checked_in_events(self):
        for version in ("wrapped-au-2", "wrapped-au-upload-1"):
            self.row.consent_version, self.row.state, self.row.show = version, "matching", None
            with patch.object(access, "attendance", return_value=set()) as attendance, \
                    patch.object(maker.mi, "confirm_show", return_value=self.review) as send:
                self.assertEqual(maker._protected(self.row, self.candidates, NOW), "failed")
            send.assert_called_once_with(PERSON_B, person_ids=[PERSON_A])
            attendance.assert_called_with(self.row.user, 2026)
        self.access.assert_not_called()

    def test_earlier_wording_rechecks_check_ins_before_delivery(self):
        self.row.consent_version = "wrapped-au-2"
        allowed = {**self.review, "events": self.review["events"][:1]}
        queued = {"show_id": PERSON_B, "state": "queued"}
        with patch.object(access, "attendance", return_value=ELIGIBLE), \
                patch.object(maker.mi, "confirm_show", side_effect=[self.review, allowed, queued]), \
                patch.object(maker.mi, "get_show", return_value=allowed):
            self.assertEqual(maker._protected(self.row, self.candidates, NOW), "queued")
        self.assertEqual(self.row.show["approved"], [{"event": "hack night", "date": "2026-05"}])
        with patch.object(access, "attendance", return_value=ELIGIBLE):
            self.assertTrue(maker._still_allowed(self.row, self.row.show["approved"]))
        with patch.object(access, "attendance", return_value=set()):
            self.assertFalse(maker._still_allowed(self.row, self.row.show["approved"]))
            self.assertEqual(maker._protected(self.row, {"show_id": PERSON_B, "state": "ready"}, NOW), "failed")
        self.access.assert_not_called()

    def test_missing_show_id_cannot_authorise_a_selection(self):
        del self.candidates["show_id"]
        with patch.object(maker.mi, "confirm_show") as send:
            self.assertEqual(maker._protected(self.row, self.candidates, NOW), "failed")
            send.assert_not_called()

    def test_unverified_removals_and_changed_or_substituted_plans_never_start(self):
        allowed = {**self.review, "events": self.review["events"][:1]}
        for result in (self.review, {**allowed, "people": [PERSON_B]}, {**allowed, "show_id": PERSON_A},
                       {**allowed, "events": []}, {**allowed, "events": allowed["events"] * 2},
                       {**allowed, "events": [{**allowed["events"][0], "photos": [{"asset_id": ASSETS[2]}]}]}):
            self.row.state, self.row.show = "matching", None
            with patch.object(maker.mi, "confirm_show", return_value=self.review) as send, \
                    patch.object(maker.mi, "get_show", return_value=result):
                self.assertEqual(maker._protected(self.row, self.candidates, NOW), "failed")
                self.assertFalse(any(c.kwargs.get("start") for c in send.call_args_list))

    def test_no_photos_at_the_years_mlai_events_never_start(self):
        self.access.return_value = set()
        with patch.object(maker.mi, "confirm_show", return_value=self.review) as send:
            self.assertEqual(maker._protected(self.row, self.candidates, NOW), "failed")
            send.assert_called_once_with(PERSON_B, person_ids=[PERSON_A])

    def test_old_manual_choice_never_authorises_the_new_automatic_render(self):
        self.row.consent_version = "wrapped-au-1"
        with patch.object(maker.mi, "confirm_show") as send:
            self.assertEqual(maker._protected(self.row, self.candidates, NOW), "failed")
            send.assert_not_called()

    def test_never_renders_unreviewed_or_legacy_uploads(self):
        self.assertEqual(maker._protected(self.row, {"show_id": PERSON_B, "state": "queued"}, NOW), "failed")
        self.row.consent_version = "wrapped-2026-pilot-1"
        self.assertEqual(maker._protected(self.row, self.candidates, NOW), "failed")

    def test_automated_portrait_stays_private_when_consent_wording_changes(self):
        self.row.selfie = {"key": "wrapped/private"}
        self.row.consent_version = "earlier-wording"
        self.assertFalse(wrapped._photo_on_file(self.row))
        self.row.show_id = None
        with self.assertRaises(wrapped.WrappedError):
            wrapped._not_media_intel(self.row)

    def test_unresolved_candidate_selection_never_stores_a_second_face_gallery(self):
        with patch.object(maker.mi, "confirm_show", return_value=self.candidates):
            self.assertEqual(maker._protected(self.row, self.candidates, NOW), "needs_admin")
        self.assertNotIn("candidates", self.row.show)
        self.assertIsNone(maker.member_view(self.row)[0]["confirm_step"])

    def test_ambiguous_strong_matches_get_no_thumbnails(self):
        self.candidates["candidates"][1]["band"] = "strong"
        self.assertEqual(maker._protected(self.row, self.candidates, NOW), "needs_admin")
        self.assertIsNone(maker.member_view(self.row)[0]["confirm_step"])
        self.assertEqual(maker.member_view(self.row)[0]["photos"], [])
