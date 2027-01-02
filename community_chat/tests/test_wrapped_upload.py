"""The temporary photo upload path. No database, production media, external network or camera required."""

import contextlib
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import wrapped, wrapped_attendance as access, wrapped_capture as capture
from community_chat import wrapped_upload as upload, wrapped_views as views
from community_chat.wrapped_models import MEDIA_INTEL, PEOPLE, WrappedRequest
from .wrapped_fixtures import photo

ELIGIBLE = {("hack night", "2026-05")}
PERSON = "01a1be6a-5ef1-777e-ade0-9f2127506da1"
OPEN = dict(DEFAULT_BACKEND_URL="https://api.example.test", COMMUNITY_CHAT_WRAPPED_YEAR=2026,
            COMMUNITY_CHAT_WRAPPED_ENABLED=True, COMMUNITY_CHAT_WRAPPED_AUDIENCE="members",
            COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=True, COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED=False,
            COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED=True)


def exif_photo():
    """A JPEG with a GPS-bearing EXIF block and a sideways orientation."""
    exif = Image.Exif()
    exif[0x0112] = 6  # Rotated 90 degrees.
    exif[0x010F] = "SensitiveCamera"
    return photo(size=(640, 480), exif=exif.tobytes())


def rgba_png():
    out = io.BytesIO()
    Image.new("RGBA", (300, 200), (0, 0, 0, 0)).save(out, "PNG")
    return out.getvalue()


@override_settings(**OPEN)
class UploadTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=18, is_authenticated=True, first_name="Ada")
        self.session = SimpleNamespace(pk="s", user_id=18, user=self.user, client_id="web", platform="web")
        self.row = None
        self.enterContext(patch.object(wrapped, "current", side_effect=lambda *a, **k: self.row))
        self.enterContext(patch.object(wrapped, "reachable", side_effect=lambda *a, **k: self.row))
        self.enterContext(patch.object(wrapped, "display_name", return_value="Ada"))
        self.enterContext(patch.object(upload.media_intel_shows, "approved_matcher", return_value=True))
        self.year_events = self.enterContext(patch.object(access, "year_events", return_value=ELIGIBLE))
        # wrapped.start's database writes.
        self.enterContext(patch.object(wrapped.transaction, "atomic", side_effect=contextlib.nullcontext))
        self.enterContext(patch.object(wrapped, "_lock_user"))
        self.enterContext(patch.object(wrapped, "member_snapshot", return_value=([], [])))
        self.consents = self.enterContext(patch.object(wrapped, "_record_consent"))
        self.events = self.enterContext(patch.object(wrapped, "_event"))
        self.saved = []
        self.enterContext(patch.object(WrappedRequest, "save", autospec=True,
                                       side_effect=lambda row, *a, **k: self.saved.append(row)))
        self.enterContext(patch.object(wrapped.maker.mi, "destination", return_value="au-destination"))
        self.sent = []
        self.match = self.enterContext(patch.object(
            wrapped.maker, "match_once", side_effect=lambda image: self.sent.append(image.read()) or "query-1"))
        self.begin = self.enterContext(patch.object(wrapped.maker, "begin"))
        # The people route: the member's tagged person, found by name.
        self.link = self.enterContext(patch.object(wrapped.people, "link_for", return_value={
            "match": "matched", "person_id": PERSON, "linked_by": "name"}))
        self.advance = self.enterContext(patch.object(wrapped.people, "advance", return_value=False))
        self.alerts = self.enterContext(patch.object(wrapped, "deliver_alert"))
        self.enterContext(patch.object(wrapped.maker, "_withdrawing", return_value=False))
        # The photo never reaches a bucket.
        for name in ("put", "put_bytes", "sign", "get_storage_bucket"):
            if hasattr(wrapped.store, name):
                self.enterContext(patch.object(wrapped.store, name, side_effect=AssertionError("stored")))

    def post(self, files=None, **fields):
        data = {"consent_version": wrapped.UPLOAD_CONSENT_VERSION, "consent_photo_match": "true", **fields}
        if files is None:
            files = {"photo": SimpleUploadedFile("me.jpg", photo(), "image/jpeg")}
        request = APIRequestFactory().post(reverse("community_chat_wrapped_upload"), {**data, **files},
                                           format="multipart")
        force_authenticate(request, user=self.user, token=self.session)
        return views.WrappedUploadView.as_view(throttle_classes=[])(request)

    def assert_refused(self, response, status, code):
        self.assertEqual((response.status_code, response.data["error"]), (status, code), response.data)
        self.match.assert_not_called()
        self.begin.assert_not_called()
        self.assertEqual(self.saved, [])

    # ------------------------------------------------------------- status

    def test_status_opens_the_upload_without_the_camera_check(self):
        status = wrapped.status(self.user, load=False)
        self.assertTrue(status["available"])
        self.assertTrue(status["seasonal"])
        self.assertEqual(status["photo"]["upload"], True)
        self.assertEqual(status["photo"]["live_capture"], False)
        self.assertEqual(status["photo"]["content_types"], ["image/jpeg", "image/png"])
        self.assertEqual(status["photo"]["max_bytes"], 8 * 1024 * 1024)

    def test_status_serves_the_upload_notice_not_the_camera_notice(self):
        consent = wrapped.status(self.user, load=False)["consent"]
        self.assertEqual(consent["version"], "wrapped-au-upload-2")
        self.assertEqual([item["key"] for item in consent["items"]], ["photo_match"])
        self.assertIn("selfie I upload", consent["items"][0]["text"])
        self.assertNotIn("camera", consent["notice"])
        self.assertNotIn("camera", consent["items"][0]["text"])
        with self.settings(COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED=False):
            self.assertEqual(wrapped.status(self.user, load=False)["consent"]["version"], "wrapped-au-3")

    def test_switch_off_closes_the_upload_and_keeps_the_old_status(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED=False):
            status = wrapped.status(self.user, load=False)
            self.assertEqual((status["available"], status["seasonal"]), (False, False))
            self.assertEqual((status["photo"]["upload"], status["photo"]["content_types"]), (False, []))
            self.assert_refused(self.post(), 503, "upload_unavailable")

    def test_the_camera_check_wins_when_both_paths_are_switched_on(self):
        row = self.media_intel_answer({"state": "needs_photo", "reason": "no_face"})
        with self.settings(COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED=True), \
                patch.object(capture, "enabled", return_value=True):
            status = wrapped.status(self.user, row)
            self.assertEqual((status["photo"]["upload"], status["photo"]["live_capture"]), (False, True))
            self.assertEqual(status["photo"]["content_types"], [])
            self.assertEqual(status["consent"]["version"], "wrapped-au-3")
            self.assertEqual(status["failure"]["message"], row.failure_message)
            self.assertEqual(status["progress_label"], wrapped.LABELS["needs_photo"])
            self.saved.clear()
            response = self.post()
            self.assert_refused(response, 409, "upload_unavailable")
            self.assertIn("camera check", response.data["detail"])

    def test_upload_needs_the_shows_switch_and_the_approved_matcher(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False):
            self.assertFalse(wrapped.status(self.user, load=False)["photo"]["upload"])
        with patch.object(upload.media_intel_shows, "approved_matcher", return_value=False):
            self.assertFalse(wrapped.status(self.user, load=False)["photo"]["upload"])
            self.assert_refused(self.post(), 503, "upload_unavailable")

    def media_intel_answer(self, answer, attempts=1):
        """A request after media-intel's answer is applied, as the worker stores it."""
        self.row = WrappedRequest(user_id=18, year=2026, state="matching", maker=MEDIA_INTEL, attempts=attempts,
                                  consent_version=wrapped.UPLOAD_CONSENT_VERSION, show={})
        wrapped.maker._apply(self.row, {"show_id": "8d2b1c3e-0000-4000-8000-000000000001", **answer},
                             wrapped.timezone.now())
        return self.row

    def test_needs_photo_asks_for_another_photo_not_a_camera_check(self):
        for reason in ("no_face", "several_faces", "face_too_small", "face_blurred", "face_turned_away", "no_match"):
            with self.subTest(reason=reason):
                row = self.media_intel_answer({"state": "needs_photo", "reason": reason})
                self.assertTrue(row.failure_message, "media-intel's camera wording is stored")
                status = wrapped.status(self.user, row)
                self.assertTrue(status["photo"]["upload"])
                self.assertEqual(status["failure"]["code"], row.failure_code)
                self.assertEqual(status["progress_label"], "Please send another photo of you.")
                self.assertNotEqual(status["failure"]["message"], row.failure_message)
                self.assertIn("photo", status["failure"]["message"])
                for camera_step in ("camera check", "closer to the camera", "Hold still", "return to the centre"):
                    self.assertNotIn(camera_step, status["failure"]["message"])

    def test_weak_match_asks_for_a_clearer_photo(self):
        row = self.media_intel_answer({"state": "needs_admin", "reason": "weak_match"})
        failure = wrapped.status(self.user, row)["failure"]
        self.assertEqual(failure["code"], "weak_match")
        self.assertEqual(failure["message"], wrapped.UPLOAD_FAILURE_MESSAGES["weak_match"])

    def test_exhausted_attempts_still_avoid_camera_wording(self):
        row = self.media_intel_answer({"state": "needs_photo", "reason": "no_face"}, attempts=wrapped.MAX_ATTEMPTS)
        status = wrapped.status(self.user, row)
        self.assertFalse(status["photo"]["upload"])
        self.assertNotIn("camera check", status["failure"]["message"])

    def test_camera_wording_returns_with_the_camera_check(self):
        row = self.media_intel_answer({"state": "needs_photo", "reason": "no_face"})
        with self.settings(COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED=False):
            status = wrapped.status(self.user, row)
        self.assertEqual(status["failure"]["message"], row.failure_message)
        self.assertEqual(status["progress_label"], wrapped.LABELS["needs_photo"])

    # ------------------------------------------------------------- start

    def test_a_tagged_member_starts_from_their_person_and_the_photo_goes_nowhere(self):
        response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response["Cache-Control"], "no-store")
        # The show-pack route is off: no photo match, no show.
        self.assertEqual(self.sent, [])
        self.match.assert_not_called()
        self.begin.assert_not_called()
        row = self.saved[-1]
        self.assertEqual((row.state, row.maker, row.consent_version, row.attempts, row.selfie),
                         ("queued", PEOPLE, "wrapped-au-upload-2", 1, None))
        self.assertEqual((row.show["route"], row.show["person_id"], row.show["linked_by"]),
                         ("people", PERSON, "name"))
        self.assertEqual(row.show["destination"], "au-destination")
        self.advance.assert_called_once_with(row.pk)
        kinds = [(c.args[1], c.kwargs) for c in self.events.call_args_list]
        self.assertEqual(kinds[0][0], "started")
        self.assertEqual(kinds[0][1]["via"], "photo_upload")
        self.assertEqual(kinds[0][1]["route"], "people")
        self.assertEqual(kinds[0][1]["consent_version"], "wrapped-au-upload-2")
        self.assertEqual(kinds[1][0], "photo_not_used")
        self.assertEqual([c.args[1:3] + c.args[4:] for c in self.consents.call_args_list],
                         [(wrapped.PHOTO_MATCH, True, "wrapped-au-upload-2"),
                          (wrapped.PIXEL_CHARACTER, False, "wrapped-au-upload-2")])

    def test_several_people_with_the_name_wait_for_an_admin_and_the_photo_goes_nowhere(self):
        for result, code in (("ambiguous", "name_ambiguous"),):
            with self.subTest(result=result):
                self.row, self.saved[:] = None, []
                self.advance.reset_mock()
                self.link.return_value = {"match": result, "candidates": []}
                response = self.post()
                self.assertEqual(response.status_code, 201, response.data)
                row = self.saved[-1]
                self.assertEqual((row.state, row.failure_code, row.show_id), ("needs_attention", code, None))
                self.assertNotIn("person_id", row.show)
                self.advance.assert_not_called()
                status = wrapped.status(self.user, row)
                self.assertEqual(status["failure"]["code"], code)
                self.assertEqual(status["failure"]["message"], wrapped.FAILURE_MESSAGES[code])
                self.assertEqual(self.sent, [])

    def untagged(self, answer):
        """A member no tagged person has the name of, and what media-intel's photo match answers."""
        self.row, self.saved[:], self.sent[:] = None, [], []
        self.advance.reset_mock()
        self.events.reset_mock()
        self.link.return_value = {"match": "none", "candidates": []}
        self.found = []
        return patch.object(wrapped.people.mi, "call", side_effect=lambda tool, arguments: (
            self.found.append((tool, arguments)) or answer))

    def test_an_untagged_members_photo_finds_and_links_an_unnamed_person(self):
        strong = {"person_id": PERSON, "band": "strong", "named": False}
        with self.untagged({"state": "matched", "candidates": [strong, {"person_id": "x", "band": "possible"}]}):
            response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        # Only the re-encoded JPEG, only to the disposable match.
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith(b"\xff\xd8\xff"))
        self.assertEqual(self.found, [("find_person_by_photo", {"query_id": "query-1"})])
        row = self.saved[-1]
        self.assertEqual((row.state, row.maker, row.show["person_id"], row.show["linked_by"], row.show["tag_pending"]),
                         ("queued", PEOPLE, PERSON, "photo", True))
        self.advance.assert_called_once_with(row.pk)
        self.assertEqual([c.args[1] for c in self.events.call_args_list], ["started", "disposal_acknowledged"])
        self.begin.assert_not_called()

    def test_a_photo_match_to_someone_named_or_to_several_waits_for_an_admin(self):
        named = {"person_id": PERSON, "band": "strong", "named": True}
        other = {"person_id": "01a2a000-0000-7000-8000-000000000002", "band": "strong", "named": False}
        for candidates in ([named], [dict(named, named=False), other]):
            with self.subTest(candidates=len(candidates)), \
                    self.untagged({"state": "matched", "candidates": candidates}):
                self.assertEqual(self.post().status_code, 201)
                row = self.saved[-1]
                self.assertEqual((row.state, row.failure_code), ("needs_attention", "name_ambiguous"))
                self.assertNotIn("person_id", row.show)
                self.advance.assert_not_called()

    def test_a_weak_missing_or_unusable_match_asks_for_another_photo(self):
        for answer, code in (({"state": "weak_match", "candidates": [{"band": "possible"}]}, "weak_match"),
                             ({"state": "no_match", "candidates": []}, "not_found_in_photos"),
                             ({"state": "photo_problem", "problem": "no_face", "candidates": []}, "photo_unusable")):
            with self.subTest(state=answer["state"]), self.untagged(answer):
                self.assertEqual(self.post().status_code, 201)
                row = self.saved[-1]
                self.assertEqual((row.state, row.failure_code, row.attempts), ("needs_photo", code, 1))
                status = wrapped.status(self.user, row)
                self.assertTrue(status["photo"]["upload"])
                self.assertEqual(status["progress_label"], "Please send another photo of you.")
                self.assertNotIn("camera", status["failure"]["message"])
                self.advance.assert_not_called()

    def test_a_photo_match_that_cannot_be_made_saves_nothing(self):
        with self.untagged({}):
            self.match.side_effect = wrapped.WrappedError("private_match_unavailable", "Try later.", 503)
            response = self.post()
        self.assertEqual((response.status_code, response.data["error"]), (503, "private_match_unavailable"))
        self.assertEqual(self.saved, [])

    def test_png_and_exif_are_re_encoded_to_a_clean_jpeg(self):
        for name, data, kind in (("me.png", rgba_png(), "image/png"), ("me.jpg", exif_photo(), "image/jpeg"),
                                 ("big.jpg", photo(size=(4000, 3000)), "image/jpeg")):
            with self.subTest(name=name):
                cleaned = upload.clean(SimpleUploadedFile(name, data, kind)).read()
                with Image.open(io.BytesIO(cleaned)) as sent:
                    self.assertEqual(sent.format, "JPEG")
                    self.assertFalse(sent.getexif())
                    self.assertLessEqual(max(sent.size), wrapped.CLIENT_PHOTO_SIDE)
                    if name == "me.jpg":
                        self.assertEqual(sent.size, (480, 640), "turned upright")
                self.assertNotIn(b"SensitiveCamera", cleaned)
                self.row = None
                self.assertEqual(self.post({"photo": SimpleUploadedFile(name, data, kind)}).status_code, 201)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_the_photo_is_never_spooled_to_a_temporary_file(self):
        with patch("django.core.files.uploadhandler.TemporaryUploadedFile",
                   side_effect=AssertionError("spooled to disk")):
            response = self.post()
        self.assertEqual(response.status_code, 201, response.data)

    def test_no_event_check_in_is_needed_to_start(self):
        self.year_events.return_value = set()
        self.assertTrue(wrapped.status(self.user, load=False)["photo"]["upload"])
        response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        self.year_events.assert_not_called()

    def test_outside_the_rollout_is_unavailable(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_AUDIENCE="allowlist", COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS=""):
            self.assert_refused(self.post(), 404, "wrapped_unavailable")

    def test_consent_must_be_given_for_the_current_wording(self):
        self.assert_refused(self.post(consent_photo_match="false"), 400, "invalid_request")
        self.assert_refused(self.post(consent_photo_match=""), 400, "invalid_request")
        self.assert_refused(self.post(consent_version="wrapped-au-1"), 409, "consent_version_changed")
        # The earlier check-in-only upload wording no longer starts a request.
        self.assert_refused(self.post(consent_version="wrapped-au-upload-1"), 409, "consent_version_changed")
        self.match.assert_not_called()
        # The camera notice does not describe an upload.
        self.assert_refused(self.post(consent_version=wrapped.CONSENT_VERSION), 409, "consent_version_changed")

    def test_a_camera_request_retries_by_upload_under_fresh_upload_consent(self):
        self.row = WrappedRequest(user_id=18, year=2026, state="needs_photo", maker=MEDIA_INTEL, attempts=1,
                                  consent_version=wrapped.CONSENT_VERSION)
        self.assertTrue(wrapped.status(self.user, self.row)["photo"]["upload"])
        response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.saved[-1].consent_version, "wrapped-au-upload-2")
        self.assertEqual(self.consents.call_args_list[0].args[4], "wrapped-au-upload-2")

    def test_an_older_opt_in_must_be_deleted_first(self):
        self.row = WrappedRequest(user_id=18, year=2026, state="needs_photo", maker=MEDIA_INTEL, attempts=1,
                                  consent_version="wrapped-au-1")
        self.assertFalse(wrapped.status(self.user, self.row)["photo"]["upload"])
        self.assert_refused(self.post(), 409, "restart_required")

    def test_an_upload_opt_in_cannot_start_through_the_camera_version(self):
        with patch.object(capture, "eligible", return_value=True), \
                patch.object(capture, "authorise_commit"), self.assertRaises(wrapped.WrappedError) as caught:
            wrapped.start(self.user, capture=None, photo=MagicMock(), consent_version=wrapped.UPLOAD_CONSENT_VERSION,
                          photo_match=True)
        self.assertEqual(caught.exception.code, "invalid_request")
        self.match.assert_not_called()

    def test_extra_fields_and_files_are_refused(self):
        self.assert_refused(self.post(consent_pixel_character="true"), 400, "invalid_request")
        two = {"photo": SimpleUploadedFile("me.jpg", photo(), "image/jpeg"),
               "other": SimpleUploadedFile("you.jpg", photo(), "image/jpeg")}
        self.assert_refused(self.post(two), 400, "invalid_request")
        self.assert_refused(self.post({}), 400, "invalid_request")

    def test_unreadable_wrong_type_and_tiny_photos_are_refused(self):
        gif = io.BytesIO()
        Image.new("RGB", (200, 200)).save(gif, "GIF")
        for data in (b"not an image", gif.getvalue(), photo(size=(40, 40)), photo(size=(5000, 200))):
            with self.subTest(size=len(data)):
                self.assert_refused(self.post({"photo": SimpleUploadedFile("me.jpg", data, "image/jpeg")}),
                                    400, "photo_invalid")

    def test_oversized_bodies_and_photos_are_refused(self):
        def big(size):
            return {"photo": SimpleUploadedFile("me.jpg", b"\xff\xd8\xff" + b"0" * size, "image/jpeg")}

        with patch.object(upload, "clean", side_effect=AssertionError("parsed")):
            self.assert_refused(self.post(big(upload.MAX_BODY)), 413, "photo_too_large")
        # A photo over the limit inside a body that fits.
        self.assert_refused(self.post(big(wrapped.MAX_PHOTO_BYTES)), 413, "photo_too_large")

    def test_a_request_changed_during_the_match_never_starts(self):
        def withdrawn_meanwhile(user, previous):
            self.row = WrappedRequest(user_id=18, year=2026, state="withdrawn")
            return {"match": "matched", "person_id": PERSON, "linked_by": "name"}

        self.link.side_effect = withdrawn_meanwhile
        response = self.post()
        self.assertEqual((response.status_code, response.data["error"]), (409, "request_changed"))
        self.begin.assert_not_called()
        self.assertEqual(self.saved, [])


    def test_retries_keep_the_attempt_limit(self):
        self.row = WrappedRequest(user_id=18, year=2026, state="needs_photo", maker=MEDIA_INTEL,
                                  attempts=wrapped.MAX_ATTEMPTS, consent_version=wrapped.UPLOAD_CONSENT_VERSION)
        self.assert_refused(self.post(), 409, "photo_attempts_exhausted")
        self.row.attempts = 1
        response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.saved[-1].attempts, 2)
        self.assertEqual(self.events.call_args_list[0].args[1], "photo_sent")

    def test_a_working_request_cannot_be_restarted(self):
        self.row = WrappedRequest(user_id=18, year=2026, state="queued", maker=MEDIA_INTEL, attempts=1,
                                  consent_version=wrapped.UPLOAD_CONSENT_VERSION)
        self.assert_refused(self.post(), 409, "wrong_state")

    def test_media_intel_outage_is_reported_and_nothing_is_saved(self):
        self.link.side_effect = wrapped.maker.mi.ShowError("unavailable", transient=True)
        response = self.post()
        self.assertEqual((response.status_code, response.data["error"]), (503, "maker_unavailable"))
        self.begin.assert_not_called()
        self.assertEqual(self.saved, [])

    def test_uploads_share_the_write_throttle(self):
        view = views.WrappedUploadView()
        view.request = SimpleNamespace(method="POST")
        self.assertEqual(view.community_chat_throttle_scope, "community_chat_wrapped_write")

    def test_the_camera_check_is_unchanged(self):
        # The default gate is still the live camera check, which stays off here.
        self.assertFalse(capture.eligible(self.user))
        with self.assertRaises(wrapped.WrappedError) as caught:
            wrapped.start(self.user, capture=None, photo=MagicMock(), consent_version=wrapped.CONSENT_VERSION,
                          photo_match=True)
        self.assertEqual(caught.exception.code, "wrapped_unavailable")
        self.match.assert_not_called()

    def test_the_old_upload_route_stays_retired(self):
        request = APIRequestFactory().post(reverse("community_chat_wrapped_start"), {"photo": "x"},
                                           format="multipart")
        force_authenticate(request, user=self.user, token=self.session)
        response = views.WrappedStartView.as_view(throttle_classes=[])(request)
        self.assertEqual(response.status_code, 410)


class HandlerTests(SimpleTestCase):
    def test_empty_bodies_ask_for_a_photo(self):
        for length in ("", "0", "nonsense"):
            with self.subTest(length=length), self.assertRaises(wrapped.WrappedError) as caught:
                upload.check_body(SimpleNamespace(META={"CONTENT_LENGTH": length}))
            self.assertEqual(caught.exception.code, "photo_required")

    def test_the_handler_keeps_any_size_in_memory(self):
        handler = upload.InMemoryUploadHandler()
        handler.handle_raw_input(None, {}, 50 * 1024 * 1024, b"x")
        self.assertTrue(handler.activated)
