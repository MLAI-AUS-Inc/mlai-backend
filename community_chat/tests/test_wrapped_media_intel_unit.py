"""MLAI Wrapped made by media-intel: the show client and the state mapping, with no database or network.

media-intel is ``FakeMediaIntel``, a labelled stand-in for its four show tools
and the face-query upload; nothing here reaches a real media-intel.
"""

import io
import json
import uuid
from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import media_intel_shows as mi
from community_chat import wrapped, wrapped_media_intel as maker, wrapped_views as views
from community_chat.wrapped_models import (
    MEDIA_INTEL, SHOW_CLEANUP, UNCONFIRMED_START, WrappedRequest, show_cleanup, show_withdrawal, shows_cleanup,
)

from .wrapped_fixtures import (
    ASSETS, MI_BASE, MI_SETTINGS, PERSON_A, PERSON_B, FakeMediaIntel, FakeResponse, Refused, photo,
)

NOW = datetime(2026, 12, 27, 1, tzinfo=tz.utc)
State = WrappedRequest.State


def request_row(**fields):
    defaults = dict(
        id=uuid.UUID("dddddddd-0000-4000-8000-000000000001"), user_id=1, year=2026, state=State.MATCHING,
        maker=MEDIA_INTEL, display_name="Ada Lovelace", character=False, attempts=1,
        stats={"year": 2026, "columns": {"Roo points earned": "120", "Level": "7", "Rank": "Prompt Heckler",
                                          "Busiest month": "March"}},
        badges=[{"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"}],
    )
    return WrappedRequest(**{**defaults, **fields})


class FakeServiceMixin:
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(**MI_SETTINGS))
        self.mi = FakeMediaIntel()
        for patcher in self.mi.patches(mi):
            self.enterContext(patcher)
        # Events are rows; these tests have no database.
        self.events = []
        self.enterContext(patch.object(wrapped, "_event", side_effect=lambda row, kind, actor=None, **d:
                                       self.events.append((kind, d))))
        cache.clear()

    def started(self, outcome="confirm", consent=False):
        self.mi.outcome = outcome
        query = mi.send_photo(photo(), "image/jpeg")
        return mi.start_show(query, **maker.show_request(request_row(character=consent)))


class ShowClientTests(FakeServiceMixin, SimpleTestCase):
    def test_a_call_names_the_workspace_and_sends_the_token_only_as_a_header(self):
        view = self.started()
        name, arguments = self.mi.calls[-1]
        self.assertEqual((name, view["state"]), ("start_wrapped_show", "confirm"))
        self.assertNotIn("mi_pat_test", json.dumps(arguments))
        self.assertEqual(arguments["external_ref"], "dddddddd-0000-4000-8000-000000000001")

    def test_the_photo_goes_to_the_one_time_upload_address_and_nowhere_else(self):
        query = mi.send_photo(b"\xff\xd8\xffphoto", "image/jpeg")
        self.assertEqual(self.mi.queries[query], (b"\xff\xd8\xffphoto", "image/jpeg"))
        self.assertEqual([name for name, _ in self.mi.calls], ["find_person_by_photo"])
        with patch.object(mi.requests, "put", return_value=FakeResponse(409, {"error": "has its photo"})):
            with self.assertRaises(mi.ShowError) as refused:
                mi.send_photo(b"\xff\xd8\xffphoto", "image/jpeg")
        self.assertEqual((refused.exception.code, refused.exception.transient), ("refused", False))
        with patch.object(self.mi, "tool_find_person_by_photo",
                          return_value={"query_id": "q", "upload_url": "http://elsewhere.test/upload"}):
            with self.assertRaises(mi.ShowError):
                mi.send_photo(b"\xff\xd8\xffphoto", "image/jpeg")

    def test_refusals_unreachable_service_and_bad_token_are_told_apart(self):
        with self.assertRaises(mi.ShowError) as gone:
            mi.get_show(uuid.uuid4())
        self.assertEqual((gone.exception.code, gone.exception.transient, gone.exception.gone), ("refused", False, True))
        self.mi.down = True
        with self.assertRaises(mi.ShowError) as down:
            mi.get_show(uuid.uuid4())
        self.assertEqual((down.exception.code, down.exception.transient), ("unavailable", True))
        self.mi.down = False
        with patch.object(mi.requests, "post", return_value=FakeResponse(401, {"error": "token"})):
            with self.assertRaises(mi.ShowError) as token:
                mi.get_show(uuid.uuid4())
        self.assertEqual((token.exception.code, token.exception.transient), ("unauthorised", True))
        with patch.object(mi.requests, "post", return_value=FakeResponse(200, {"jsonrpc": "2.0", "result": {}})):
            with self.assertRaises(mi.ShowError) as unreadable:
                mi.get_show(uuid.uuid4())
        self.assertTrue(unreadable.exception.transient)

    def test_nothing_is_sent_while_media_intel_is_not_connected(self):
        with self.settings(MEDIA_INTEL_ACCESS_TOKEN=""):
            with self.assertRaises(mi.ShowError) as unset:
                mi.get_show(uuid.uuid4())
        self.assertEqual(unset.exception.code, "not_connected")
        self.assertEqual(self.mi.calls, [])

    def test_links_must_be_https_or_media_intel_itself(self):
        self.assertTrue(mi._checked_link("https://files.example.test/a?sig=1"))
        self.assertTrue(mi._checked_link(f"{MI_BASE}/api/mcp/face-queries/x?t=1"))
        with self.settings(MEDIA_INTEL_BASE_URL="http://media-intel.internal:8080"):
            self.assertTrue(mi._checked_link("http://media-intel.internal:8080/api/mcp/face-queries/x"))
            for url in ("http://169.254.169.254/latest", "file:///etc/passwd", "https://user:pw@files.test/a", "", None):
                with self.subTest(url=url), self.assertRaises(mi.ShowError):
                    mi._checked_link(url)

    def test_a_withdrawn_show_counts_as_withdrawn(self):
        show_id = self.started()["show_id"]
        mi.withdraw_show(show_id)
        mi.withdraw_show(show_id)
        self.assertEqual(self.mi.shows, {})
        self.mi.down = True
        with self.assertRaises(mi.ShowError):
            mi.withdraw_show(show_id)

    def test_every_photo_carries_the_members_own_deadline_in_utc(self):
        # 01:02:03.9 at UTC+11 on 24 December is 14:02:03 UTC on 23 December (RFC 3339, whole seconds).
        deadline = datetime(2026, 12, 24, 1, 2, 3, 900000, tzinfo=tz(timedelta(hours=11)))
        query = mi.send_photo(photo(), "image/jpeg")
        show_id = mi.start_show(query, **maker.show_request(request_row()), photo_expires_at=deadline)["show_id"]
        self.assertEqual(self.mi.calls[-1][1]["photo_expires_at"], "2026-12-23T14:02:03Z")
        query = mi.send_photo(photo(), "image/jpeg")
        mi.another_photo(show_id, query, photo_expires_at=deadline)
        self.assertEqual(self.mi.calls[-1], ("start_wrapped_show", {
            "show_id": show_id, "query_id": query, "photo_expires_at": "2026-12-23T14:02:03Z"}))

    def test_every_show_for_a_request_can_be_withdrawn_by_its_reference(self):
        ref = "dddddddd-0000-4000-8000-000000000001"
        self.started()
        self.started()
        mi.withdraw_shows_for(ref)
        self.assertEqual((self.mi.shows, self.mi.calls[-1]), ({}, ("withdraw_wrapped_show", {"external_ref": ref})))
        mi.withdraw_shows_for(ref)
        with patch.object(self.mi, "tool_withdraw_wrapped_show", side_effect=Refused("No such show in this workspace.")):
            mi.withdraw_shows_for(ref)
        self.mi.down = True
        with self.assertRaises(mi.ShowError):
            mi.withdraw_shows_for(ref)

    def test_downloads_stop_at_their_limit(self):
        url = self.mi._link("big", b"x" * 2048)
        body, size, content_type = mi.download(url, max_bytes=4096)
        self.assertEqual((body.read(), size, content_type), (b"x" * 2048, 2048, "image/jpeg"))
        with self.assertRaises(mi.ShowError) as large:
            mi.download(url, max_bytes=1024)
        self.assertEqual((large.exception.code, large.exception.transient), ("too_large", False))
        with self.assertRaises(mi.ShowError) as expired:
            mi.download(url.replace("big", "gone"), max_bytes=4096)
        self.assertTrue(expired.exception.transient)


class ShowRequestTests(SimpleTestCase):
    def test_the_show_is_told_only_what_the_video_shows(self):
        sent = maker.show_request(request_row(character=True, display_name="A" * 80))
        self.assertEqual(sent["display_name"], "A" * 60)
        self.assertEqual(sent["stats"], [
            {"key": "Roo points earned", "label": "Roo points earned", "value": "120"},
            {"key": "Busiest month", "label": "Busiest month", "value": "March"},
        ])
        self.assertEqual(sent["level_up"], {"level": "7", "rank": "Prompt Heckler"})
        self.assertEqual(sent["badges"], [{"id": "events.first-checkin", "name": "First Check-in"}])
        self.assertEqual((sent["photo_consent"], sent["year"]), (True, 2026))
        self.assertEqual(set(sent), {"display_name", "external_ref", "photo_consent", "year", "stats", "badges",
                                     "level_up"})

    def test_a_member_without_numbers_still_gets_a_show(self):
        sent = maker.show_request(request_row(stats=None, badges=[], display_name=""))
        self.assertEqual((sent["stats"], sent["badges"], sent["level_up"], sent["display_name"]),
                         ([], [], {}, "MLAI member"))


class ViewSliceTests(FakeServiceMixin, SimpleTestCase):
    def test_candidates_keep_ids_bands_and_numbered_faces_but_no_names_or_links(self):
        view = self.started()
        shown = maker.view_slice(view)
        self.assertEqual([(c["id"], c["band"], c["faces"]) for c in shown["candidates"]],
                         [(PERSON_A, "strong", [1, 2]), (PERSON_B, "possible", [3])])
        stored = json.dumps(shown)
        for leaked in ("Sam", "Unknown person", "https://", "issued="):
            self.assertNotIn(leaked, stored)

    def test_numbers_never_change_and_are_never_reused(self):
        first = maker.view_slice(self.started())
        show_id = next(iter(self.mi.shows))
        review = maker.view_slice(mi.confirm_show(show_id, person_ids=[PERSON_A]), first)
        self.assertEqual([p["number"] for p in review["photos"]], [4, 5, 6, 7])
        self.assertEqual(review["numbers"]["face:%s:%s" % (PERSON_A, ASSETS[0])], 1)
        again = maker.view_slice(mi.confirm_show(show_id, remove_asset_ids=[ASSETS[1]]), review)
        self.assertEqual([p["number"] for p in again["photos"]], [4, 6, 7])
        self.assertEqual((again["excluded"], again["people"]), ([ASSETS[1]], [PERSON_A]))

    def test_the_people_offered_are_kept_after_the_people_step(self):
        first = maker.view_slice(self.started())
        show_id = next(iter(self.mi.shows))
        review = maker.view_slice(mi.confirm_show(show_id, person_ids=[PERSON_A]), first)
        self.assertNotIn("candidates", review)
        self.assertEqual(review["offered"], sorted([PERSON_A, PERSON_B]))

    def test_the_queue_and_stage_come_through_as_numbers(self):
        self.started()
        show_id = next(iter(self.mi.shows))
        mi.confirm_show(show_id, person_ids=[PERSON_A])
        queued = maker.view_slice(mi.confirm_show(show_id, start=True))
        self.assertEqual(queued["queue"], {"position": 2, "ahead": 1, "estimated_start_seconds": 600,
                                           "estimated_ready_seconds": 1200})
        self.mi.advance(show_id, "making", stage="character")
        making = maker.view_slice(mi.get_show(show_id))
        self.assertEqual((making["stage"], making.get("queue")), ("character", None))

    def test_thumbnail_links_line_up_with_the_numbers(self):
        view = self.started()
        links = maker._links(view)
        self.assertEqual(sorted(links), sorted(maker.view_slice(view)["numbers"]))
        self.assertTrue(all(url.startswith("https://files.") for url in links.values()))


class ApplyTests(FakeServiceMixin, SimpleTestCase):
    def apply(self, view, row=None):
        row = row or request_row()
        return row, maker._apply(row, view, NOW)

    def test_media_intel_states_map_onto_the_member_states(self):
        cases = [
            ({"state": "needs_photo", "reason": "no_face", "photos_left": 4}, State.NEEDS_PHOTO, "photo_unusable"),
            ({"state": "needs_photo", "reason": "no_match", "photos_left": 4}, State.NEEDS_PHOTO, "not_found_in_photos"),
            ({"state": "confirm", "candidates": []}, State.CONFIRM, ""),
            ({"state": "review", "events": []}, State.CONFIRM, ""),
            ({"state": "needs_admin", "reason": "weak_match"}, State.NEEDS_ATTENTION, "weak_match"),
            ({"state": "needs_admin", "reason": "claimed"}, State.NEEDS_ATTENTION, "claimed"),
            ({"state": "queued"}, State.QUEUED, ""),
            ({"state": "making", "stage": "rendering"}, State.MAKING, ""),
            ({"state": "ready"}, State.MAKING, ""),
            ({"state": "failed", "reason": "no_photos"}, State.FAILED, "not_found_in_photos"),
            ({"state": "failed", "reason": "render_failed"}, State.FAILED, "could_not_make"),
        ]
        for view, state, code in cases:
            with self.subTest(view=view):
                row, _ = self.apply(view)
                self.assertEqual((row.state, row.failure_code), (state, code))
                if code:
                    self.assertTrue(row.failure_message or code == "could_not_make")

    def test_only_a_new_stop_for_an_owner_raises_an_alert(self):
        row, _ = self.apply({"state": "needs_admin", "reason": "weak_match"})
        self.assertEqual(row.alert_due, "attention")
        row.alert_due = ""
        self.apply({"state": "needs_admin", "reason": "weak_match"}, row)
        self.assertEqual(row.alert_due, "")
        self.apply({"state": "needs_admin", "reason": "claimed"}, row)
        self.assertEqual(row.alert_due, "attention")

    def test_reads_are_spaced_by_state_and_a_ready_show_is_copied_at_once(self):
        expected = {"confirm": timedelta(minutes=10), "needs_admin": timedelta(minutes=2),
                    "queued": timedelta(minutes=1), "making": timedelta(seconds=30), "ready": timedelta(0)}
        for state, wait in expected.items():
            with self.subTest(state=state):
                row, _ = self.apply({"state": state, "reason": "weak_match"})
                self.assertEqual(row.sync_after, NOW + wait)
        for state in ("needs_photo", "failed"):
            row, _ = self.apply({"state": state})
            self.assertIsNone(row.sync_after)

    def test_a_show_out_of_photos_to_try_uses_up_the_members_attempts(self):
        row, _ = self.apply({"state": "needs_photo", "reason": "face_blurred", "photos_left": 0})
        self.assertEqual(row.attempts, wrapped.MAX_ATTEMPTS)

    def test_an_unknown_state_is_not_taken_and_the_show_is_read_again(self):
        shown = {"state": "queued", "reason": "", "numbers": {}}
        row = request_row(state=State.QUEUED, show=shown, sync_after=NOW + timedelta(hours=1))
        self.assertIsNone(maker._apply(row, {"state": "brand_new"}, NOW))
        self.assertEqual((row.state, row.show, row.sync_after), (State.QUEUED, shown, NOW + maker.RETRY))

    def test_an_answer_that_cannot_be_read_is_not_taken_and_the_show_is_read_again(self):
        shown = {"state": "queued", "reason": "", "numbers": {}}
        row = request_row(state=State.QUEUED, show=shown, sync_after=NOW + timedelta(hours=1))
        broken = {"state": "confirm", "candidates": [{"person_id": PERSON_A, "faces": 7}]}
        self.assertIsNone(maker._apply(row, broken, NOW))
        self.assertEqual((row.state, row.show, row.sync_after), (State.QUEUED, shown, NOW + maker.RETRY))


class AnswerTests(SimpleTestCase):
    PEOPLE = {"state": "confirm", "candidates": [{"id": PERSON_A, "band": "strong", "chosen": False, "faces": []}]}
    PHOTOS = {"state": "review", "people": [PERSON_A], "excluded": [ASSETS[3]], "offered": [PERSON_A, PERSON_B],
              "photos": [{"id": a, "number": n} for n, a in enumerate(ASSETS[:3], 1)]}

    def test_the_people_step_takes_only_offered_candidates(self):
        self.assertEqual(maker._answers(self.PEOPLE, [PERSON_A], [], False), {"person_ids": [PERSON_A]})
        for people, exclude, make in (([], [], False), ([PERSON_B], [], False), ([PERSON_A], [ASSETS[0]], False),
                                      ([PERSON_A], [], True), (["not-an-id"], [], False)):
            with self.subTest(people=people, exclude=exclude, make=make), self.assertRaises(wrapped.WrappedError):
                maker._answers(self.PEOPLE, people, exclude, make)

    def test_the_photos_step_sends_what_changed(self):
        self.assertEqual(maker._answers(self.PHOTOS, [], [ASSETS[3]], False), {})
        self.assertEqual(maker._answers(self.PHOTOS, [PERSON_A], [ASSETS[0], ASSETS[3]], True),
                         {"remove_asset_ids": [ASSETS[0]], "start": True})
        self.assertEqual(maker._answers(self.PHOTOS, [], [], False), {"restore_asset_ids": [ASSETS[3]]})
        self.assertEqual(maker._answers(self.PHOTOS, [PERSON_A, PERSON_B], [ASSETS[3]], False),
                         {"person_ids": sorted([PERSON_A, PERSON_B])})
        with self.assertRaises(wrapped.WrappedError):
            maker._answers(self.PHOTOS, [], [str(uuid.uuid4())], False)

    def test_the_photos_step_takes_only_people_offered_earlier(self):
        with self.assertRaises(wrapped.WrappedError):
            maker._answers(self.PHOTOS, [PERSON_A, str(uuid.uuid4())], [ASSETS[3]], False)
        with self.assertRaises(wrapped.WrappedError):
            maker._answers({**self.PHOTOS, "offered": []}, [PERSON_B], [ASSETS[3]], False)


class ConfirmCallTests(FakeServiceMixin, SimpleTestCase):
    def reviewed(self, consent):
        self.started(consent=consent)
        show_id = next(iter(self.mi.shows))
        mi.confirm_show(show_id, person_ids=[PERSON_A])
        return request_row(character=consent, show_id=uuid.UUID(show_id))

    def test_a_drawn_character_is_paid_for_up_to_media_intels_estimate(self):
        row = self.reviewed(consent=True)
        view = maker._confirm_call(row, {"start": True, "remove_asset_ids": [ASSETS[0]]})
        self.assertEqual((view["state"], view["character"]["source"]), ("queued", "pending"))
        tries = [args for name, args in self.mi.calls if name == "confirm_wrapped_show" and args.get("start")]
        self.assertEqual([t.get("max_cost_usd") for t in tries], [None, 1.48])
        self.assertTrue(all(t["remove_asset_ids"] == [ASSETS[0]] for t in tries))

    def test_without_the_consent_nothing_is_spent(self):
        row = self.reviewed(consent=False)
        view = maker._confirm_call(row, {"start": True})
        self.assertEqual((view["state"], view["character"]["source"]), ("queued", "stock"))
        self.assertFalse(any("max_cost_usd" in args for _, args in self.mi.calls))

    def test_a_refused_payment_falls_back_to_the_stock_character(self):
        row = self.reviewed(consent=True)
        real = self.mi.tool_confirm_wrapped_show

        def no_spending(**arguments):
            if arguments.get("max_cost_usd") is not None:
                from .wrapped_fixtures import Refused
                raise Refused("This assistant isn't allowed to spend.")
            return real(**arguments)

        with patch.object(self.mi, "tool_confirm_wrapped_show", side_effect=no_spending):
            view = maker._confirm_call(row, {"start": True})
        self.assertEqual((view["state"], view["character"]["source"]), ("queued", "stock"))
        self.assertIn(("stock_character", {"reason": "estimate"}), self.events)


class MemberViewTests(SimpleTestCase):
    def test_the_confirm_steps_queue_and_stage_show_in_the_status(self):
        people = request_row(state=State.CONFIRM, show={"state": "confirm", "candidates": [
            {"id": PERSON_A, "band": "strong", "chosen": True, "faces": [1, 2]}]})
        view, label = maker.member_view(people)
        self.assertEqual((view["confirm_step"], label), ("people", None))
        self.assertEqual(view["candidates"], [{"id": PERSON_A, "band": "strong", "chosen": True,
                                               "faces": [{"number": 1}, {"number": 2}]}])
        photos = request_row(state=State.CONFIRM, show={
            "state": "review", "excluded": [ASSETS[1]], "not_queued": True,
            "photos": [{"id": ASSETS[0], "number": 4, "event": "Hack Night", "date": "2026-03", "shot": "solo"}]})
        view, label = maker.member_view(photos)
        self.assertEqual((view["confirm_step"], view["excluded_photos"], label),
                         ("photos", [ASSETS[1]], maker.NOT_QUEUED))
        queued = request_row(state=State.QUEUED, show={"state": "queued", "queue": {
            "position": 3, "ahead": 2, "estimated_start_seconds": 1200, "estimated_ready_seconds": 1790}})
        view, label = maker.member_view(queued)
        self.assertEqual(view["queue"]["position"], 3)
        self.assertEqual(label, "You're number 3 in the queue. About 30 minutes until it's ready.")
        making = request_row(state=State.MAKING, show={"state": "making", "stage": "character"})
        self.assertEqual(maker.member_view(making)[1], "Drawing your character…")

    def test_an_operator_request_has_no_show_fields(self):
        view, label = maker.member_view(request_row(maker="", state=State.QUEUED, show=None))
        self.assertEqual((view, label), ({"candidates": [], "photos": [], "excluded_photos": [],
                                          "confirm_step": None, "queue": None}, None))
        self.assertEqual(maker.member_view(None)[0]["candidates"], [])


class ThumbnailTests(FakeServiceMixin, SimpleTestCase):
    def confirming(self):
        view = self.started()
        return request_row(state=State.CONFIRM, show_id=uuid.UUID(view["show_id"]), show=maker.view_slice(view))

    def test_a_shown_picture_comes_through_the_backend(self):
        row = self.confirming()
        data, content_type = maker.thumbnail(row, 3)
        self.assertEqual((data[:3], content_type), (b"\xff\xd8\xff", "image/jpeg"))
        reads = len(self.mi.calls)
        maker.thumbnail(row, 1)
        self.assertEqual(len(self.mi.calls), reads, "links are reused for a few seconds")

    def test_only_pictures_on_the_members_current_screen(self):
        row = self.confirming()
        row.show["numbers"]["photo:stale"] = 99
        for number in (99, 42):
            with self.subTest(number=number), self.assertRaises(wrapped.WrappedError) as missing:
                maker.thumbnail(row, number)
            self.assertEqual(missing.exception.status, 404)
        row.state = State.QUEUED
        with self.assertRaises(wrapped.WrappedError):
            maker.thumbnail(row, 1)

    def test_anything_but_a_picture_is_refused(self):
        row = self.confirming()
        page = (io.BytesIO(b"<html>not a face</html>"), 23, "image/jpeg")
        with patch.object(mi, "download", return_value=page), self.assertRaises(wrapped.WrappedError) as refused:
            maker.thumbnail(row, 1)
        self.assertEqual(refused.exception.code, "photo_not_found")

    def test_an_unreachable_media_intel_is_a_retry(self):
        row = self.confirming()
        self.mi.down = True
        with self.assertRaises(wrapped.WrappedError) as down:
            maker.thumbnail(row, 1)
        self.assertEqual((down.exception.code, down.exception.status), ("maker_unavailable", 503))


class WiringTests(SimpleTestCase):
    def test_a_show_cleanup_is_not_a_storage_prefix(self):
        prefix = show_cleanup("cccccccc-0000-4000-8000-000000000001")
        self.assertTrue(prefix.startswith(SHOW_CLEANUP))
        self.assertFalse(prefix.startswith("wrapped/"))
        self.assertTrue(shows_cleanup(uuid.uuid4()).startswith(SHOW_CLEANUP))

    def test_a_lost_start_is_withdrawn_by_the_requests_reference(self):
        show_id = uuid.UUID("cccccccc-0000-4000-8000-000000000001")
        self.assertIsNone(show_withdrawal(request_row()))
        self.assertEqual(show_withdrawal(request_row(show_id=show_id)), show_cleanup(show_id))
        lost = request_row(show_id=show_id, show={UNCONFIRMED_START: True})
        self.assertEqual(show_withdrawal(lost), shows_cleanup(lost.pk))
        self.assertEqual(show_withdrawal(request_row(show={UNCONFIRMED_START: True})), shows_cleanup(lost.pk))

    def test_a_reference_cleanup_withdraws_by_reference(self):
        with patch.object(mi, "withdraw_shows_for") as by_reference, patch.object(mi, "withdraw_show") as by_id, \
                patch.object(wrapped, "WrappedCleanup"):
            wrapped.purge(shows_cleanup("dddddddd-0000-4000-8000-000000000001"))
            wrapped.purge(show_cleanup("cccccccc-0000-4000-8000-000000000001"))
        by_reference.assert_called_once_with("dddddddd-0000-4000-8000-000000000001")
        by_id.assert_called_once_with("cccccccc-0000-4000-8000-000000000001")

    def test_the_owner_alert_says_where_to_look(self):
        row = request_row(state=State.NEEDS_ATTENTION, failure_code="weak_match")
        text = wrapped._alert_text(row, "attention")
        self.assertIn("Automatic shows", text)
        self.assertIn(str(row.pk), text)

    def test_confirm_passes_make_on(self):
        user = type("Member", (), {"is_authenticated": True, "pk": 1})()
        request = APIRequestFactory().post("/x/", {"people": [PERSON_A], "make": True}, format="json")
        force_authenticate(request, user=user)
        with patch.object(wrapped, "confirm") as confirm, patch.object(wrapped, "status", return_value={}):
            response = views.WrappedConfirmView.as_view(throttle_classes=[])(request)
        self.assertEqual(response.status_code, 200)
        confirm.assert_called_once_with(user, people=[PERSON_A], exclude_photos=[], make=True)

    def test_a_thumbnail_is_served_as_bytes(self):
        user = type("Member", (), {"is_authenticated": True, "pk": 1})()
        request = APIRequestFactory().get("/x/")
        force_authenticate(request, user=user)
        with patch.object(wrapped, "thumbnail", return_value=(b"\xff\xd8\xffjpeg", "image/jpeg")):
            response = views.WrappedPhotoView.as_view(throttle_classes=[])(request, number=2)
        self.assertEqual((response.status_code, response["Content-Type"], response.content),
                         (200, "image/jpeg", b"\xff\xd8\xffjpeg"))
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_picture_types_are_read_from_the_bytes(self):
        self.assertEqual(maker._picture_type(photo()), "image/jpeg")
        self.assertEqual(maker._picture_type(photo("PNG")), "image/png")
        self.assertEqual(maker._picture_type(b"RIFF\x00\x00\x00\x00WEBPVP8 "), "image/webp")
        self.assertIsNone(maker._picture_type(b"GIF89a"))

    def test_requests_is_the_only_transport(self):
        self.assertIs(mi.requests, requests)
