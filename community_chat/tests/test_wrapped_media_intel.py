"""MLAI Wrapped made by media-intel, end to end through the member and admin endpoints.

media-intel is ``FakeMediaIntel``, a labelled stand-in for its show tools; no
test reaches a real media-intel. Storage is the in-memory ``FakeBucket``.
"""

import io
import json
from datetime import timedelta, timezone as tz
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import media_intel_shows as mi
from community_chat import wrapped, wrapped_media_intel as maker, wrapped_storage, wrapped_views as views
from community_chat.onboarding_models import CommunityMemberConsent, CommunityMemberProfile
from community_chat.wrapped_models import MEDIA_INTEL, WrappedCleanup, WrappedRequest, show_cleanup
from core.models import User
from roo.models import PointsAdmin

from .wrapped_fixtures import ASSETS, MI_SETTINGS, MP4, PERSON_A, PERSON_B, FakeBucket, FakeMediaIntel, photo

STATS = {"year": 2026, "as_of": "2026-12-23T01:00:00+00:00",
         "columns": {"Roo points earned": "120", "Level": "7", "Rank": "Prompt Heckler"}}
BADGES = [{"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"}]
CONSENT = {"consent_version": wrapped.CONSENT_VERSION, "consent_photo_match": "true"}
State = WrappedRequest.State


def rfc3339(moment):
    return moment.astimezone(tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        self.ada = User.objects.create(email="ada@example.test", first_name="Augusta", last_name="King")
        CommunityMemberProfile.objects.create(user=self.ada, first_name="Ada", last_name="Lovelace", status="approved")
        self.operator = User.objects.create(email="op@example.test", first_name="Olive", slack_id="UOP")
        PointsAdmin.objects.create(slack_user_id="UOP", user=self.operator, role="admin")
        self.enterContext(self.settings(COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS=str(self.ada.pk)))
        self.bucket = FakeBucket()
        self.enterContext(patch.object(wrapped_storage, "get_storage_bucket", return_value=self.bucket))
        self.enterContext(patch.object(wrapped, "member_snapshot", return_value=(STATS, BADGES)))
        self.slack = self.enterContext(
            patch("integrations.services.slack.SlackService.send_message", return_value=(True, "1.2")))
        self.enterContext(patch("community_chat.admin_views.is_mlai_admin_request", return_value=True))
        self.mi = FakeMediaIntel()
        for patcher in self.mi.patches(mi):
            self.enterContext(patcher)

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

    def start(self, image=None, **fields):
        data = {**CONSENT, **fields,
                "photo": SimpleUploadedFile("me.jpg", image or photo(), content_type="image/jpeg")}
        return self.call(views.WrappedStartView, "post", self.ada, data, format="multipart")

    def confirm(self, **body):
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

    def to_review(self):
        self.assertEqual(self.start().status_code, 201)
        response = self.confirm(people=[PERSON_A])
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def made(self, **show):
        self.to_review()
        self.assertEqual(self.confirm(make=True).status_code, 200)
        self.mi.advance(str(self.row().show_id), "ready", **show)
        self.due()
        return wrapped.tick()

    # ------------------------------------------------------------ the flag

    def test_with_the_flag_off_the_operator_queue_is_unchanged(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False):
            response = self.start()
            self.assertEqual((response.status_code, response.data["state"]), (201, "queued"))
            self.assertEqual(wrapped.tick()["photos_sent"], 0)
        row = self.row()
        self.assertEqual((row.maker, row.show_id, row.sync_after), ("", None, None))
        self.assertEqual(self.mi.calls, [])
        self.assertIn("New MLAI Wrapped", self.slack.call_args.args[1])
        self.assertEqual(len(self.bucket.names()), 1, "the operator still needs the photo")
        # Turning the flag on later leaves this request with the operator.
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.assertEqual(self.mi.calls, [])

    # ------------------------------------------------------------ the happy path

    def test_the_photo_goes_to_media_intel_and_the_backend_copy_is_deleted(self):
        response = self.start(consent_pixel_character="true")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.tools(), ["find_person_by_photo", "start_wrapped_show"])
        start = self.mi.calls[1][1]
        self.assertEqual((start["display_name"], start["photo_consent"], start["external_ref"], start["year"]),
                         ("Ada Lovelace", True, str(self.row().pk), 2026))
        self.assertEqual(start["level_up"], {"level": "7", "rank": "Prompt Heckler"})
        self.assertEqual(start["stats"], [{"key": "Roo points earned", "label": "Roo points earned", "value": "120"}])
        self.assertNotIn("ada@example.test", json.dumps(self.mi.calls))
        self.assertEqual(self.bucket.names(), [], "the selfie went once media-intel had it")
        row = self.row()
        self.assertEqual((row.maker, row.state, row.selfie, row.alert_due), (MEDIA_INTEL, "confirm", None, ""))
        self.slack.assert_not_called()
        status = response.data
        self.assertEqual((status["state"], status["confirm_step"], status["working"]), ("confirm", "people", False))
        self.assertEqual([(c["id"], c["band"], [f["number"] for f in c["faces"]]) for c in status["candidates"]],
                         [(PERSON_A, "strong", [1, 2]), (PERSON_B, "possible", [3])])
        self.assertNotIn("Sam", json.dumps(status, default=str))
        kinds = list(row.events.values_list("kind", flat=True))
        self.assertEqual(kinds[:2], ["started", "photo_sent_to_maker"])
        self.assertIn("photo_deleted", kinds)

    def test_a_member_confirms_leaves_photos_out_and_gets_their_video(self):
        review = self.to_review()
        self.assertEqual((review["state"], review["confirm_step"]), ("confirm", "photos"))
        self.assertEqual([p["id"] for p in review["photos"]], ASSETS)
        left_out = self.confirm(exclude_photos=[ASSETS[1]]).data
        self.assertEqual((left_out["excluded_photos"], len(left_out["photos"])), ([ASSETS[1]], 3))
        thumbnail = self.call(views.WrappedPhotoView, "get", self.ada, number=left_out["photos"][0]["number"])
        self.assertEqual((thumbnail.status_code, thumbnail["Content-Type"]), (200, "image/jpeg"))
        queued = self.confirm(exclude_photos=[ASSETS[1]], make=True).data
        self.assertEqual((queued["state"], queued["working"], queued["queue"]["position"]), ("queued", True, 2))
        self.assertTrue(queued["progress_label"].startswith("You're number 2 in the queue."))
        self.assertEqual(self.show()["removed"], [ASSETS[1]])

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
        self.assertTrue(ready["video"]["url"].startswith("https://storage.example.test/wrapped/"))
        stored = self.bucket.names()
        self.assertEqual([name.rsplit("/", 1)[1] for name in stored], ["poster.jpg", "video.mp4"])
        self.assertEqual(self.bucket.objects[stored[1]].data, MP4)
        row = self.row()
        self.assertEqual((row.poster["width"], row.poster["height"]), (1200, 630))
        self.assertEqual((row.sync_after, WrappedCleanup.objects.count()), (None, 0))
        self.assertEqual(self.call(views.WrappedShareView, "post", self.ada, {"public": True}).status_code, 200)

    def test_a_drawn_character_is_paid_only_up_to_the_estimate(self):
        self.assertEqual(self.start(consent_pixel_character="true").status_code, 201)
        self.confirm(people=[PERSON_A])
        self.assertEqual(self.confirm(make=True).data["state"], "queued")
        starts = [args for name, args in self.mi.calls if name == "confirm_wrapped_show" and args.get("start")]
        self.assertEqual([args.get("max_cost_usd") for args in starts], [None, 1.48])
        self.assertEqual(self.show()["character"], "pending")

    def test_without_the_character_consent_nothing_is_spent(self):
        self.to_review()
        self.confirm(make=True)
        self.assertFalse(any("max_cost_usd" in args for _, args in self.mi.calls))
        self.assertEqual(self.show()["character"], "stock")

    def test_confirm_steps_refuse_what_the_member_was_not_shown(self):
        self.assertEqual(self.start().status_code, 201)
        for body in ({"people": []}, {"people": ["aaaaaaaa-0000-4000-8000-000000000099"]},
                     {"people": [PERSON_A], "make": True}, {"people": [PERSON_A], "make": "maybe"}):
            with self.subTest(body=body):
                self.assertEqual(self.confirm(**body).status_code, 400)
        self.confirm(people=[PERSON_A])
        self.assertEqual(self.confirm(exclude_photos=["bbbbbbbb-0000-4000-8000-000000000099"]).status_code, 400)
        self.assertEqual(self.call(views.WrappedPhotoView, "get", self.ada, number=1).status_code, 404,
                         "a face from the earlier step is no longer on screen")

    def test_photos_that_changed_meanwhile_are_shown_again_not_queued(self):
        self.to_review()
        real = self.mi.tool_confirm_wrapped_show

        def changed(**arguments):
            view = real(**{**arguments, "start": False})
            return {**view, "queued": False, "not_queued": "Nothing was queued."} if arguments.get("start") else view

        with patch.object(self.mi, "tool_confirm_wrapped_show", side_effect=changed):
            status = self.confirm(make=True).data
        self.assertEqual((status["state"], status["progress_label"]), ("confirm", maker.NOT_QUEUED))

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
        self.assertEqual(second["state"], "confirm")
        self.assertEqual((self.row().show_id, self.row().attempts), (show_id, 2))
        again = [args for name, args in self.mi.calls if name == "start_wrapped_show"][-1]
        self.assertEqual(set(again), {"show_id", "query_id", "photo_expires_at"})
        # The new photo's own deadline: a day from when the member sent it.
        self.assertEqual(again["photo_expires_at"], rfc3339(later + timedelta(hours=24)))

    def test_a_changed_character_tick_starts_a_new_show(self):
        self.mi.outcome = "needs_photo"
        self.start(consent_pixel_character="true")
        first = str(self.row().show_id)
        self.mi.outcome = "confirm"
        self.assertEqual(self.start(consent_pixel_character="false").data["state"], "confirm")
        self.assertNotIn(first, self.mi.shows)
        start = [args for name, args in self.mi.calls if name == "start_wrapped_show"][-1]
        self.assertEqual((start.get("show_id"), start["photo_consent"]), (None, False))

    def test_a_weak_match_waits_for_an_owner_and_takes_a_clearer_photo(self):
        self.mi.outcome = "weak"
        status = self.start().data
        self.assertEqual((status["state"], status["failure"]["code"], status["working"]),
                         ("needs_attention", "weak_match", True))
        self.assertIn("Automatic shows", self.slack.call_args.args[1])
        self.mi.outcome = "confirm"
        self.assertEqual(self.start().data["state"], "confirm")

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
        self.assertEqual(self.status()["confirm_step"], "people")

    # ------------------------------------------------------------ media-intel down or refusing

    def test_an_unreachable_media_intel_keeps_the_photo_until_the_worker_gets_through(self):
        self.mi.down = True
        status = self.start().data
        self.assertEqual((status["state"], status["working"]), ("matching", True))
        self.assertEqual(len(self.bucket.names()), 1)
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 0)
        self.mi.down = False
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 1)
        self.assertEqual((self.status()["state"], self.bucket.names()), ("confirm", []))

    def test_a_photo_handed_over_late_keeps_the_members_own_deadline(self):
        self.mi.down = True
        sent_at = timezone.now()
        with patch("django.utils.timezone.now", return_value=sent_at):
            self.start()
        # media-intel comes back 23 hours later: it is told to delete the photo an hour from then, not a day.
        with patch("django.utils.timezone.now", return_value=sent_at + timedelta(hours=23)):
            self.mi.down = False
            self.due()
            self.assertEqual(wrapped.tick()["photos_sent"], 1)
        start = [args for name, args in self.mi.calls if name == "start_wrapped_show"][-1]
        self.assertEqual(start["photo_expires_at"], rfc3339(sent_at + timedelta(hours=24)))
        self.assertEqual(self.show()["photo_expires_at"], rfc3339(sent_at + timedelta(hours=24)))

    def test_a_replacement_photo_media_intel_took_is_followed_after_our_copy_expires(self):
        self.mi.outcome = "needs_photo"
        self.start()
        show_id = str(self.row().show_id)
        # media-intel takes the clearer photo, but its answer never arrives.
        self.mi.outcome = "confirm"
        self.mi.lose_answer = {"start_wrapped_show"}
        self.assertEqual(self.start().data["state"], "matching")
        self.assertEqual(self.mi.shows[show_id]["state"], "confirm")
        self.mi.down = True
        self.due()
        wrapped.tick()
        WrappedRequest.objects.update(selfie_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(wrapped.tick()["photos_expired"], 1)
        self.assertEqual((self.status()["state"], self.bucket.names()), ("needs_photo", []))
        self.mi.down = False
        self.due()
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        status = self.status()
        self.assertEqual((status["state"], status["confirm_step"]), ("confirm", "people"))

    def test_a_replacement_photo_media_intel_never_got_is_asked_for_again(self):
        self.mi.outcome = "needs_photo"
        self.start()
        self.mi.down = True
        self.start()
        self.mi.down = False
        WrappedRequest.objects.update(selfie_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        status = self.status()
        self.assertEqual((status["state"], status["failure"]["code"]), ("needs_photo", "photo_expired"))
        self.assertEqual(wrapped.worker_status()["shows_due"], 0, "then it waits for the member, unread")

    def test_a_photo_media_intel_never_took_is_still_deleted_at_its_deadline(self):
        self.mi.down = True
        self.start()
        WrappedRequest.objects.update(selfie_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(wrapped.tick()["photos_expired"], 1)
        status = self.status()
        self.assertEqual((status["state"], status["failure"]["code"]), ("needs_photo", "photo_expired"))
        self.assertEqual(self.bucket.names(), [])

    def test_repeated_refusals_pull_in_an_admin_and_drop_the_photo(self):
        self.mi.outcome = "refuse"
        self.start()
        for _ in range(maker.MAX_REFUSALS - 1):
            self.due()
            wrapped.tick()
        status = self.status()
        self.assertEqual((status["state"], status["failure"]["code"]), ("needs_attention", "could_not_start"))
        self.assertEqual(self.bucket.names(), [])
        self.assertIn("refused to start", self.slack.call_args.args[1])
        # No show exists, so an operator can ask for the photo again once media-intel is fixed.
        asked = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "needs_photo"},
                          request_id=self.row().pk)
        self.assertEqual(asked.status_code, 200, asked.data)
        self.mi.outcome = "confirm"
        self.assertEqual(self.start().data["state"], "confirm")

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
        self.assertEqual((self.status()["confirm_step"], self.row().show_id), ("people", row.show_id))

    def test_a_show_that_breaks_the_worker_does_not_stop_the_rest_of_the_pass(self):
        self.to_review()
        WrappedCleanup.objects.create(prefix="wrapped/elsewhere/", due=timezone.now())
        self.due()
        with patch.object(self.mi, "tool_get_wrapped_show", side_effect=RuntimeError("bad answer")):
            result = wrapped.tick()
        self.assertEqual((result["shows_read"], result["prefixes_cleaned"]), (0, 1))
        self.assertEqual(WrappedCleanup.objects.count(), 0)
        self.assertGreater(self.row().sync_after, timezone.now(), "a show that breaks waits its turn")

    def test_a_start_answer_that_cannot_be_read_keeps_the_show(self):
        real = self.mi.tool_start_wrapped_show

        def malformed(**arguments):
            view = real(**arguments)
            return {**view, "candidates": [{"person_id": PERSON_A, "faces": 7}]}

        with patch.object(self.mi, "tool_start_wrapped_show", side_effect=malformed):
            self.start()
        row = self.row()
        self.assertIn(str(row.show_id), self.mi.shows)
        self.assertEqual((row.state, row.selfie), ("matching", None))
        self.due()
        self.assertEqual(wrapped.tick()["shows_read"], 1)
        self.assertEqual(self.tools().count("start_wrapped_show"), 1, "no second show for the same photo")
        self.assertEqual((self.status()["confirm_step"], self.row().show_id), ("people", row.show_id))

    def test_a_person_never_offered_cannot_be_chosen_at_the_photos_step(self):
        self.to_review()
        response = self.confirm(people=["aaaaaaaa-0000-4000-8000-000000000099"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.confirm(people=[PERSON_A, PERSON_B]).status_code, 200)

    def test_a_show_withdrawn_in_media_intel_fails_the_request(self):
        self.to_review()
        self.confirm(make=True)
        del self.mi.shows[str(self.row().show_id)]
        self.due()
        wrapped.tick()
        row = self.row()
        self.assertEqual((row.state, row.show_id, row.failure_code), ("failed", None, "could_not_make"))

    def test_a_failed_show_is_withdrawn_and_a_new_start_makes_a_new_one(self):
        self.to_review()
        self.confirm(make=True)
        first = str(self.row().show_id)
        self.mi.advance(first, "failed", reason="render_failed")
        self.due()
        wrapped.tick()
        self.assertEqual(self.status()["state"], "failed")
        self.assertNotIn(first, self.mi.shows)
        self.assertEqual(self.start().data["state"], "confirm")
        self.assertNotEqual(str(self.row().show_id), first)

    def test_files_that_are_not_a_video_fail_the_request(self):
        self.made(video=b"<html>error page</html>")
        row = self.row()
        self.assertEqual((row.state, row.video, row.show_id), ("failed", None, None))
        self.assertEqual(self.bucket.names(), [])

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
        self.to_review()
        show_id = str(self.row().show_id)
        self.mi.down = True
        self.call(views.WrappedView, "delete", self.ada)
        self.assertEqual(WrappedCleanup.objects.filter(prefix=show_cleanup(show_id)).count(), 1)
        self.mi.down = False
        WrappedCleanup.objects.update(due=timezone.now())
        out = io.StringIO()
        call_command("process_wrapped", stdout=out)
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual(WrappedCleanup.objects.count(), 0)

    def test_deleting_the_account_withdraws_the_show(self):
        self.to_review()
        show_id = str(self.row().show_id)
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        self.assertNotIn(show_id, self.mi.shows)
        self.assertEqual(WrappedCleanup.objects.count(), 0)

    # ------------------------------------------------------------ a start whose answer was lost

    def lost_start(self):
        self.mi.lose_answer = {"start_wrapped_show"}
        status = self.start().data
        self.assertEqual((status["state"], self.row().show_id), ("matching", None))
        ref = str(self.row().pk)
        self.assertEqual(len(self.mi.shows_for(ref)), 1, "media-intel made the show; only its answer was lost")
        return ref

    def test_withdrawing_after_a_lost_start_withdraws_the_show_by_its_reference(self):
        ref = self.lost_start()
        self.call(views.WrappedView, "delete", self.ada)
        self.assertEqual(self.mi.shows_for(ref), [])
        withdrawals = [args for name, args in self.mi.calls if name == "withdraw_wrapped_show"]
        self.assertEqual(withdrawals, [{"external_ref": ref}])
        self.assertEqual(WrappedCleanup.objects.count(), 0)

    def test_deleting_the_account_after_a_lost_start_withdraws_the_show_by_its_reference(self):
        ref = self.lost_start()
        with self.captureOnCommitCallbacks(execute=True):
            self.ada.delete()
        self.assertEqual(self.mi.shows_for(ref), [])
        self.assertEqual(WrappedCleanup.objects.count(), 0)

    def test_a_retried_start_after_a_lost_one_still_ends_every_show_for_the_request(self):
        ref = self.lost_start()
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 1)
        self.assertEqual(self.status()["state"], "confirm")
        self.assertEqual(len(self.mi.shows_for(ref)), 2)
        self.mi.down = True
        self.call(views.WrappedView, "delete", self.ada)
        self.mi.down = False
        WrappedCleanup.objects.update(due=timezone.now())
        wrapped.tick()
        self.assertEqual((self.mi.shows_for(ref), WrappedCleanup.objects.count()), ([], 0))

    def test_no_new_show_starts_while_a_lost_one_is_still_being_withdrawn(self):
        ref = self.lost_start()
        old = self.mi.shows_for(ref)
        self.mi.down = True
        stopped = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "failed"},
                            request_id=self.row().pk)
        self.assertEqual(stopped.status_code, 200, stopped.data)
        self.mi.down = False
        self.assertEqual(self.start().data["state"], "matching")
        self.assertEqual(self.mi.shows_for(ref), old, "the withdrawal would take a new show with it")
        WrappedCleanup.objects.update(due=timezone.now())
        self.due()
        wrapped.tick()
        self.assertEqual(self.mi.shows_for(ref), [])
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 1)
        self.assertEqual(self.mi.shows_for(ref), [str(self.row().show_id)])

    def starts(self):
        return [args for name, args in self.mi.calls if name == "start_wrapped_show"]

    def test_a_changed_tick_waits_for_the_old_show_to_be_withdrawn(self):
        self.mi.outcome = "needs_photo"
        self.start(consent_pixel_character="true")
        old = str(self.row().show_id)
        self.mi.outcome = "confirm"
        self.mi.down = True
        self.assertEqual(self.start(consent_pixel_character="false").data["state"], "matching")
        self.mi.down = False
        self.due()
        wrapped.tick()
        self.assertEqual(len(self.starts()), 1, "a new start would share the old show's external_ref")
        self.assertIn(old, self.mi.shows)
        WrappedCleanup.objects.update(due=timezone.now())
        wrapped.tick()
        self.assertNotIn(old, self.mi.shows)
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 1)
        self.assertEqual([args["photo_consent"] for args in self.starts()], [True, False])
        self.assertEqual(self.status()["state"], "confirm")

    def test_a_restart_from_failed_waits_for_the_failed_show_to_be_withdrawn(self):
        self.to_review()
        old = str(self.row().show_id)
        self.mi.down = True
        stopped = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "failed"},
                            request_id=self.row().pk)
        self.assertEqual(stopped.status_code, 200, stopped.data)
        self.mi.down = False
        self.assertEqual(self.start().data["state"], "matching")
        self.assertEqual(len(self.starts()), 1)
        WrappedCleanup.objects.update(due=timezone.now())
        self.due()
        wrapped.tick()
        self.assertNotIn(old, self.mi.shows)
        self.due()
        self.assertEqual(wrapped.tick()["photos_sent"], 1)
        self.assertEqual(len(self.starts()), 2)
        self.assertNotEqual(str(self.row().show_id), old)

    def test_a_video_slower_to_download_than_its_links_live_still_gets_its_poster(self):
        self.to_review()
        self.assertEqual(self.confirm(make=True).status_code, 200)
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
        self.to_review()
        self.confirm(make=True)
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
        self.to_review()
        pk = self.row().pk
        refused = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "queued"}, request_id=pk)
        self.assertEqual((refused.status_code, refused.data["error"]), (409, "made_by_media_intel"))
        upload = self.call(views.AdminWrappedUploadView, "post", self.operator, {
            "video": {"size_bytes": 10, "content_type": "video/mp4"},
            "poster": {"size_bytes": 10, "content_type": "image/jpeg"}}, request_id=pk)
        self.assertEqual(upload.status_code, 409)
        detail = self.call(views.AdminWrappedDetailView, "get", self.operator, request_id=pk).data["request"]
        self.assertEqual((detail["maker"], detail["show"]["state"]), ("media_intel", "review"))
        show_id = str(self.row().show_id)
        stopped = self.call(views.AdminWrappedStateView, "post", self.operator, {"state": "failed"}, request_id=pk)
        self.assertEqual(stopped.status_code, 200, stopped.data)
        self.assertNotIn(show_id, self.mi.shows)

    def test_turning_the_flag_off_still_follows_shows_already_under_way(self):
        self.to_review()
        self.confirm(make=True)
        with self.settings(COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False):
            self.mi.advance(str(self.row().show_id), "ready")
            self.due()
            wrapped.tick()
            self.assertEqual(self.status()["state"], "ready")

    def test_worker_status_counts_shows(self):
        self.to_review()
        status = wrapped.worker_status()
        self.assertEqual((status["shows_live"], status["photos_to_send"], status["shows_to_withdraw"]), (1, 0, 0))
