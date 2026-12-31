"""MLAI Wrapped made by media-intel: the show client and the state mapping, with no database or network.

media-intel is ``FakeMediaIntel``, a labelled stand-in for its four show tools
and the face-query upload; nothing here reaches a real media-intel.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

import requests
from django.core import signing
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings
from PIL import Image
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import media_intel, media_intel_shows as mi
from community_chat import wrapped, wrapped_media_intel as maker, wrapped_views as views
from community_chat.wrapped_models import (
    MEDIA_INTEL, SHOW_CLEANUP, UNCONFIRMED_START, WrappedRequest, show_cleanup, show_withdrawal, shows_cleanup,
)

from .wrapped_fixtures import (
    ASSETS, MI_BASE, MI_FILES, MI_SETTINGS, MP4, PERSON_A, PERSON_B, FakeMediaIntel, FakeResponse, Refused, photo,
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
        self.assertEqual(self.mi.queries[query], "matched")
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

    def test_unapproved_origins_and_unknown_privacy_terms_block_the_upload(self):
        self.assertTrue(mi.checked_link(f"{MI_BASE}/api/mcp/face-queries/x?t=1"))
        for url in ("https://files.example.test/a", "http://169.254.169.254/latest", "file:///etc/passwd",
                    "https://user:pw@files.test/a", "", None):
            with self.subTest(url=url), self.assertRaises(mi.ShowError):
                mi.checked_link(url)
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE="other"), self.assertRaises(mi.ShowError):
            mi.send_photo(photo(), "image/jpeg")
        self.assertEqual(self.mi.calls, [])
        for url, mode in [(MI_BASE, None), ("https://elsewhere.test", "au-ephemeral-v1")]:
            with patch.object(self.mi, "tool_find_person_by_photo", return_value={
                    "query_id": "x", "upload_url": url + "/upload", "privacy": mode,
            }), patch.object(mi.requests, "put") as send:
                with self.assertRaises(mi.ShowError):
                    mi.send_photo(photo(), "image/jpeg")
                send.assert_not_called()

    def test_matching_requires_a_disposal_receipt_for_the_exact_query(self):
        grant = self.mi.tool_find_person_by_photo()
        self.enterContext(patch.object(self.mi, "tool_find_person_by_photo", return_value=grant))
        for reply in ({}, {"query_id": grant["query_id"], "state": "received"},
                      {"query_id": "other", "camera_data_discarded": True}):
            with patch.object(mi.requests, "put", return_value=FakeResponse(200, reply)):
                with self.assertRaises(mi.ShowError) as error:
                    mi.send_photo(photo(), "image/jpeg")
                self.assertEqual(error.exception.code, "missing_disposal_receipt")

    def test_a_withdrawn_show_counts_as_withdrawn(self):
        show_id = self.started()["show_id"]
        mi.withdraw_show(show_id)
        mi.withdraw_show(show_id)
        self.assertEqual(self.mi.shows, {})
        self.mi.down = True
        with self.assertRaises(mi.ShowError):
            mi.withdraw_show(show_id)

    def test_no_deferred_photo_deletion_or_portrait_consent_on_start_or_retry(self):
        query = mi.send_photo(photo(), "image/jpeg")
        request = maker.show_request(request_row())
        with self.assertRaises(mi.ShowError):
            mi.start_show(query, **{**request, "photo_consent": True})
        show_id = mi.start_show(query, **request)["show_id"]
        self.assertIs(self.mi.calls[-1][1]["photo_consent"], False)
        self.assertNotIn("photo_expires_at", self.mi.calls[-1][1])
        query = mi.send_photo(photo(), "image/jpeg")
        mi.another_photo(show_id, query)
        self.assertEqual(self.mi.calls[-1], ("start_wrapped_show", {"show_id": show_id, "query_id": query}))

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

    def test_withdrawal_retries_if_the_pinned_workspace_or_service_changed(self):
        for key in ("MEDIA_INTEL_BASE_URL", "MEDIA_INTEL_WORKSPACE_ID"):
            with self.settings(**{key: "https://other.example.test"}), self.assertRaises(mi.ShowError):
                mi.withdraw_show("a")
        self.assertEqual(self.mi.calls, [])

    def test_withdrawal_needs_a_positive_receipt_for_the_correct_target(self):
        for answer in ({}, {"withdrawn": False, "show_id": "a"}, {"withdrawn": True, "show_id": "other"},
                       {"withdrawn": -1, "external_ref": "a"}, {"withdrawn": 0, "external_ref": "other"}):
            with patch.object(mi, "call", return_value=answer):
                with self.assertRaises(mi.ShowError):
                    mi.withdraw_show("a")
                with self.assertRaises(mi.ShowError):
                    mi.withdraw_shows_for("a")
        with patch.object(mi, "call", side_effect=mi.ShowError(
                "refused", "Cannot confirm no such show exists", transient=False)):
            with self.assertRaises(mi.ShowError):
                mi.withdraw_show("a")

    def test_media_intels_receipt_for_a_withdrawal_by_reference_is_accepted(self):
        """media-intel answers ``withdrawn`` as whether any went and ``withdrawn_count`` as how many.

        Taking only an integer ``withdrawn`` refused every one of these, so the same withdrawal ran every
        five minutes for good.
        """
        for answer in ({"withdrawn": False, "withdrawn_count": 0, "show_ids": [], "external_ref": "a"},
                       {"withdrawn": True, "withdrawn_count": 2, "show_ids": ["s1", "s2"], "external_ref": "a"}):
            with patch.object(mi, "call", return_value=answer):
                mi.withdraw_shows_for("a")
        for answer in ({"withdrawn": True, "external_ref": "a"},
                       {"withdrawn": True, "withdrawn_count": -1, "external_ref": "a"},
                       {"withdrawn": True, "withdrawn_count": True, "external_ref": "a"},
                       {"withdrawn": True, "withdrawn_count": 1, "external_ref": "other"}):
            with patch.object(mi, "call", return_value=answer), self.assertRaises(mi.ShowError):
                mi.withdraw_shows_for("a")

    def test_a_peek_reads_only_the_first_bytes_from_an_approved_origin(self):
        url = self.mi._link("show.mp4", b"0123456789" * 100, "video/mp4")
        self.assertEqual(mi.peek(url, 8), (b"01234567", 1000))
        self.assertEqual(self.mi.reads, [("show.mp4", "range")])
        with patch.object(mi.requests, "get", return_value=FakeResponse(200, content=b"abc" * 10)):
            self.assertEqual(mi.peek(url, 4), (b"abca", 30), "a server that ignores the range still gives only the head")
        for refused in ("https://elsewhere.test/show.mp4", None):
            with self.subTest(url=refused), self.assertRaises(mi.ShowError) as error:
                mi.peek(refused, 8)
            self.assertFalse(error.exception.transient)
        with self.assertRaises(mi.ShowError) as expired:
            mi.peek(url.replace("show.mp4", "gone.mp4"), 8)
        self.assertTrue(expired.exception.transient)

    def test_a_peek_reports_the_served_size_only_when_the_server_states_it(self):
        url = self.mi._link("show.mp4", b"0123456789", "video/mp4")
        # RFC 9110 section 14.4: a 206's Content-Range is "bytes first-last/complete-length".
        for status, headers, size in (
                (206, {"Content-Range": "bytes 0-7/5000"}, 5000),
                (206, {"Content-Range": "bytes 0-7/*"}, None),
                (206, {"Content-Range": "bytes 2-9/5000"}, None),
                (206, {}, None),
                (200, {"Content-Length": "5000"}, 5000),
                (200, {"Content-Length": ""}, None),
                (200, {"Content-Length": "5000", "Content-Encoding": "gzip"}, None),
                (206, {"Content-Range": "bytes 0-7/5000", "Content-Encoding": "br"}, None)):
            answer = FakeResponse(status, content=b"0123456789"[:8 if status == 206 else 10], content_type="video/mp4")
            answer.headers.pop("Content-Length", None)
            answer.headers.update(headers)
            with self.subTest(status=status, headers=headers), patch.object(mi.requests, "get", return_value=answer):
                self.assertEqual(mi.peek(url, 8), (b"01234567", size))
        with patch.object(mi.requests, "get", return_value=FakeResponse(200, content=b"x")) as get:
            mi.peek(url, 8)
        self.assertEqual(get.call_args.kwargs["headers"], {"Range": "bytes=0-7", "Accept-Encoding": "identity"})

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


class MatcherConnectionTests(FakeServiceMixin, SimpleTestCase):
    dedicated = {
        "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_" + key: MI_SETTINGS["MEDIA_INTEL_" + key]
        for key in ("BASE_URL", "WORKSPACE_ID", "ACCESS_TOKEN")
    }

    def test_dedicated_workspace_is_isolated_from_the_admin_export(self):
        with self.settings(**self.dedicated, MEDIA_INTEL_ACCESS_TOKEN="", MEDIA_INTEL_BASE_URL="",
                           MEDIA_INTEL_WORKSPACE_ID=""):
            self.assertTrue(mi.configured())
            self.assertFalse(media_intel.configured())
            show = self.started()
            self.assertEqual(mi.get_show(show["show_id"])["state"], "confirm")
            mi.withdraw_show(show["show_id"])
            self.assertEqual(self.mi.shows, {})

    def test_an_incomplete_override_never_inherits_the_other_workspace(self):
        for field in self.dedicated:
            with self.subTest(field=field), self.settings(**{**self.dedicated, field: ""}):
                self.assertFalse(mi.configured())
                self.assertTrue(media_intel.configured())
                with self.assertRaises(mi.ShowError):
                    mi.send_photo(photo(), "image/jpeg")
                with self.assertRaises(mi.ShowError):
                    mi.withdraw_show("old")
        self.assertEqual(self.mi.calls, [])

    def test_mcp_json_text_and_event_stream_keep_the_same_privacy_checks(self):
        grant = self.mi.tool_find_person_by_photo()
        result = {"content": [{"type": "text", "text": json.dumps(grant)}]}
        self.enterContext(patch.object(mi.secrets, "randbits", return_value=1))
        message = {"jsonrpc": "2.0", "id": 1, "result": result}
        response = FakeResponse(body=message, content_type="text/event-stream")
        response.text = "event: message\ndata: " + json.dumps(message) + "\n\n"
        with patch.object(mi.requests, "post", return_value=response):
            self.assertEqual(mi.send_photo(photo(), "image/jpeg"), grant["query_id"])
        for change in ({"id": 2}, {"result": {**result, "structuredContent": []}}, {"id": True}):
            with self.subTest(change=list(change)), patch.object(mi.requests, "post", return_value=FakeResponse(
                    body={**message, **change})), patch.object(mi.requests, "put") as upload:
                with self.assertRaises(mi.ShowError):
                    mi.send_photo(photo(), "image/jpeg")
                upload.assert_not_called()

    def test_removing_the_pins_cannot_direct_cleanup_to_the_bulk_export_workspace(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_ORIGINS="", COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE=""):
            self.assertTrue(media_intel.configured())
            with self.assertRaises(mi.ShowError) as error:
                mi.withdraw_show("old")
            self.assertEqual(error.exception.code, "cleanup_destination_changed")
            self.assertTrue(error.exception.transient)
            self.assertFalse(self.mi.calls)

    def test_respects_media_intel_grant_limits_before_upload(self):
        for change in ({"accepts": ["image/png"]}, {"max_bytes": 1}, {"max_bytes": True},
                       {"query_id": " "}, {"privacy": None}):
            answer = {**self.mi.tool_find_person_by_photo(), **change}
            with self.subTest(change=change), patch.object(mi, "call", return_value=answer), \
                    patch.object(mi.requests, "put") as upload:
                with self.assertRaises(mi.ShowError):
                    mi.send_photo(photo(), "image/jpeg")
                upload.assert_not_called()

    def check(self, *, probe=True, succeeds=True):
        out = io.StringIO()
        with patch("community_chat.wrapped_capture.os.access", return_value=True), \
                patch("community_chat.wrapped_storage.get_storage_bucket", side_effect=AssertionError("no bucket")):
            if succeeds:
                call_command("check_wrapped_matcher", probe=probe, stdout=out)
            else:
                with self.assertRaises(CommandError):
                    call_command("check_wrapped_matcher", probe=probe, stdout=out)
        for private in (MI_BASE, MI_SETTINGS["MEDIA_INTEL_ACCESS_TOKEN"], MI_SETTINGS["MEDIA_INTEL_WORKSPACE_ID"],
                        "private-data", "ticket", *self.mi.queries):
            self.assertNotIn(private, out.getvalue())
        return json.loads(out.getvalue())

    def test_preflight_is_offline_by_default_and_a_probe_uses_only_a_blank_jpeg(self):
        with self.settings(**self.dedicated, COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED=False,
                           COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED=False):
            self.assertEqual(self.check(probe=False)["matcher"], "unchecked")
            self.assertEqual(self.mi.calls, [])
            with patch.object(mi.requests, "put", wraps=self.mi.put) as upload:
                result = self.check()
            received = Image.open(io.BytesIO(upload.call_args.kwargs["data"]))
            self.assertEqual(received.format, "JPEG")
            self.assertEqual(received.getextrema(), ((128, 128),) * 3)
            self.assertEqual(result["matcher"], "disposal_acknowledged")
            self.assertEqual(result["connection"], "dedicated")
            self.assertFalse(result["rollout"]["capture"])
            self.assertEqual(self.mi.calls, [("find_person_by_photo", {})])
            self.assertFalse(self.mi.shows)

    def test_no_bucket_is_needed_for_the_check_or_for_shows(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_BUCKET=""):
            self.assertTrue(mi.approved_matcher())
            report = self.check()
            self.assertNotIn("bucket", report)
            self.assertEqual(report["matcher"], "disposal_acknowledged")
            self.assertEqual(self.started()["state"], "confirm")

    def test_without_the_pins_no_photo_or_show_reaches_media_intel(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE="another"):
            self.assertFalse(mi.approved_matcher())
            self.assertEqual(mi.file_origins(), [])
            for attempt in (lambda: mi.start_show("unusable", **maker.show_request(request_row())),
                            lambda: mi.send_photo(photo(), "image/jpeg"), lambda: mi.get_show(uuid.uuid4())):
                with self.assertRaises(mi.ShowError) as error:
                    attempt()
                self.assertEqual((error.exception.code, error.exception.transient), ("unapproved_deployment", False))
        self.assertEqual(self.mi.calls, [])

    def test_probe_distinguishes_missing_access_old_service_and_missing_receipt(self):
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE="another"):
            self.assertEqual(self.check(succeeds=False)["matcher"], "unchecked")
            self.assertFalse(self.mi.calls)
        legacy = self.mi.tool_find_person_by_photo()
        del legacy["privacy"]
        with patch.object(self.mi, "tool_find_person_by_photo", return_value=legacy), \
                patch.object(mi.requests, "put") as upload:
            self.assertEqual(self.check(succeeds=False)["matcher"], "private_match_unavailable")
            upload.assert_not_called()
        with patch.object(mi.requests, "put", return_value=FakeResponse(200, {"state": "received"})):
            self.assertEqual(self.check(succeeds=False)["matcher"], "missing_disposal_receipt")
        with patch.object(self.mi, "tool_find_person_by_photo", side_effect=Refused("private-data")):
            self.assertEqual(self.check(succeeds=False)["matcher"], "refused")
        self.assertFalse(self.mi.shows)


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
        self.assertEqual((sent["photo_consent"], sent["year"]), (False, 2026))
        self.assertEqual(set(sent), {"display_name", "external_ref", "photo_consent", "year", "stats", "badges",
                                     "level_up"})

    def test_a_member_without_numbers_still_gets_a_show(self):
        sent = maker.show_request(request_row(stats=None, badges=[], display_name=""))
        self.assertEqual((sent["stats"], sent["badges"], sent["level_up"], sent["display_name"]),
                         ([], [], {}, "MLAI member"))


class ViewSliceTests(FakeServiceMixin, SimpleTestCase):
    def test_no_person_or_asset_ids_links_or_names_are_stored(self):
        match = self.started()
        plan = mi.confirm_show(match["show_id"], person_ids=[PERSON_A])
        for view in (match, plan):
            self.assertEqual(set(maker.view_slice(view)), {"state", "reason"})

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


class ApplyTests(FakeServiceMixin, SimpleTestCase):
    def apply(self, view, row=None):
        row = row or request_row()
        return row, maker._apply(row, view, NOW)

    def test_media_intel_states_map_onto_the_member_states(self):
        cases = [
            ({"state": "needs_photo", "reason": "no_face", "photos_left": 4}, State.NEEDS_PHOTO, "photo_unusable"),
            ({"state": "needs_photo", "reason": "no_match", "photos_left": 4}, State.NEEDS_PHOTO, "not_found_in_photos"),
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
        expected = {"needs_admin": timedelta(minutes=2),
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


class FinishedFilesTests(FakeServiceMixin, SimpleTestCase):
    """A ready show's video and poster stay in media-intel; the backend checks them and links to them."""

    def ready(self, **files):
        show_id = self.started()["show_id"]
        self.mi.advance(show_id, "ready", **files)
        self.mi.calls.clear()
        return show_id

    def row(self, ready_show, **fields):
        video = {"source": MEDIA_INTEL, "content_type": wrapped.VIDEO_TYPE, "size_bytes": len(MP4)}
        poster = {"source": MEDIA_INTEL, "content_type": wrapped.POSTER_TYPE, "size_bytes": 10}
        return request_row(**{"state": State.READY, "show_id": uuid.UUID(ready_show), "video": video,
                              "poster": poster, **fields})

    def test_the_check_reads_the_video_head_and_poster_and_keeps_no_link(self):
        show_id = self.ready()
        video, poster = maker._checked_files(self.mi.view(show_id))
        self.assertEqual(video, {"source": MEDIA_INTEL, "content_type": "video/mp4", "size_bytes": len(MP4)})
        self.assertEqual((poster["source"], poster["width"], poster["height"]), (MEDIA_INTEL, 1200, 630))
        self.assertEqual(self.mi.reads, [(f"show-{show_id}.mp4", "range"), (f"show-{show_id}.jpg", "whole")])
        self.assertNotIn("http", json.dumps([video, poster]))

    def test_files_that_are_not_what_they_claim_are_refused_for_good(self):
        missing = object()
        for files, size in (({"video": b"<html>"}, missing), ({"poster": b"<html>"}, missing),
                            ({}, wrapped.MAX_VIDEO_BYTES + 1), ({}, True), ({}, 0), ({}, None)):
            with self.subTest(files=list(files), size=size):
                view = self.mi.view(self.ready(**files))
                if size is not missing:
                    view["video_bytes"] = size
                with self.assertRaises(mi.ShowError) as error:
                    maker._checked_files(view)
                self.assertFalse(error.exception.transient)

    def test_the_served_video_must_be_the_size_the_show_reports(self):
        claimed = len(MP4)
        cases = (
            ("serves more than it says", {"served": claimed + 1}),
            ("serves an oversized file and claims one byte", {"served": wrapped.MAX_VIDEO_BYTES + 1, "claim": 1}),
            ("says one byte for an eight-byte head", {"claim": 1}),
            ("states no size", {"served": "unstated"}),
            ("ignores the range and serves more", {"ignore": True, "served": claimed + 1}),
        )
        for label, case in cases:
            with self.subTest(label):
                self.mi.ignore_range = case.get("ignore", False)
                show_id = self.ready()
                key = f"show-{show_id}.mp4"
                view = self.mi.view(show_id)
                if "claim" in case:
                    view["video_bytes"] = case["claim"]
                if case.get("served") == "unstated":
                    answer = FakeResponse(206, content=MP4[:8], content_type="video/mp4")
                    get = patch.object(mi.requests, "get", return_value=answer)
                else:
                    self.mi.served_sizes[key] = case.get("served", claimed)
                    get = contextlib.nullcontext()
                with get, self.assertRaises(mi.ShowError) as error:
                    maker._checked_files(view)
                self.assertEqual((error.exception.code, error.exception.transient), ("not_a_video", False))
                self.assertFalse([read for read in self.mi.reads if read[0] == key and read[1] == "whole"])

    def test_only_a_request_holding_stored_files_has_a_storage_folder_to_empty(self):
        from community_chat import wrapped_storage

        show_id = self.ready()
        row = self.row(show_id)
        self.assertIsNone(wrapped_storage.stored_prefix(row), "media-intel keeps everything of this one")
        self.assertIsNone(wrapped_storage.stored_prefix(self.row(show_id, state=State.WITHDRAWN, video=None,
                                                                 poster=None, show_id=None)))
        earlier = {"key": f"wrapped/au/wrapped.test/{row.pk}/show/0123456789abcdef/video.mp4", "generation": "1"}
        for fields, folder in (
                ({"video": earlier}, f"wrapped/au/wrapped.test/{row.pk}/"),
                ({"poster": {"key": f"wrapped/{row.pk}/show/a/poster.jpg"}}, f"wrapped/{row.pk}/"),
                ({"selfie": {"key": f"wrapped/{row.pk}/selfie/t/photo.jpg"}}, f"wrapped/{row.pk}/"),
                ({"upload": {"token": "t", "video": {"key": f"wrapped/{row.pk}/show/t/video.mp4"}}}, f"wrapped/{row.pk}/"),
                ({"maker": "", "video": None, "poster": None}, f"wrapped/{row.pk}/")):
            with self.subTest(fields=list(fields)):
                self.assertEqual(wrapped_storage.stored_prefix(self.row(show_id, **fields)), folder)

    def test_a_server_that_ignores_the_range_is_still_checked_without_a_full_read(self):
        self.mi.ignore_range = True
        show_id = self.ready()
        video, _ = maker._checked_files(self.mi.view(show_id))
        self.assertEqual(video["size_bytes"], len(MP4))
        self.assertEqual(self.mi.reads[0], (f"show-{show_id}.mp4", "range ignored"))

    def test_a_link_is_fresh_checked_and_reused_only_briefly(self):
        show_id = self.ready()
        row = self.row(show_id)
        link = maker.media_link(row, "video")
        self.assertTrue(link.startswith(f"{MI_FILES}/show-{show_id}.mp4?"))
        self.assertEqual(maker.media_link(row, "video"), link)
        self.assertEqual([name for name, _ in self.mi.calls], ["get_wrapped_show"])
        self.assertTrue(maker.media_link(row, "poster").startswith(f"{MI_FILES}/show-{show_id}.jpg?"))
        cache.clear()
        self.mi.now += 30
        self.assertNotEqual(maker.media_link(row, "video"), link)
        self.assertEqual(maker.LINK_REUSE, 20, "well inside media-intel's 60 seconds")
        with patch.object(maker.cache, "get", side_effect=ConnectionError("cache down")), \
                patch.object(maker.cache, "set", side_effect=ConnectionError("cache down")):
            self.assertTrue(maker.media_link(row, "video").startswith(MI_FILES), "a cache outage only costs a read")

    def test_a_link_elsewhere_or_from_another_show_is_never_given(self):
        show_id = self.ready()
        row = self.row(show_id)
        view = self.mi.view(show_id)
        for change in ({"video_url": "https://elsewhere.test/show.mp4"}, {"show_id": PERSON_B},
                       {"character": {"source": "drawn"}}, {"state": "making"}):
            with self.subTest(change=list(change)), \
                    patch.object(mi, "get_show", return_value={**view, **change}), self.assertRaises(mi.ShowError):
                maker.media_link(row, "video")
        self.assertIsNone(cache.get(f"wrapped:media-link:{row.pk}:{row.show_id}:video"))

    def test_no_link_for_a_request_it_does_not_serve(self):
        show_id = self.ready()
        stored = {"key": "wrapped/x/show/a/video.mp4", "generation": "1"}
        for row, kind in ((self.row(show_id, state=State.MAKING), "video"), (self.row(show_id, video=stored), "video"),
                          (self.row(show_id, show_id=None), "video"), (self.row(show_id), "selfie"),
                          (self.row(show_id, show={"destination": "elsewhere"}), "video")):
            with self.subTest(state=row.state, kind=kind), self.assertRaises(mi.ShowError):
                maker.media_link(row, kind)
        self.assertEqual(self.mi.calls, [])

    def test_a_show_gone_from_media_intel_fails_the_request(self):
        show_id = self.ready()
        del self.mi.shows[show_id]
        with patch.object(maker, "_gone_after_ready") as gone, self.assertRaises(mi.ShowError) as error:
            maker.media_link(self.row(show_id), "video")
        self.assertTrue(error.exception.gone)
        gone.assert_called_once_with(self.row(show_id).pk, uuid.UUID(show_id))
        self.mi.down = True
        with patch.object(maker, "_gone_after_ready") as gone, self.assertRaises(mi.ShowError) as error:
            maker.media_link(self.row(show_id), "video")
        self.assertTrue(error.exception.transient)
        gone.assert_not_called()

    def test_the_member_is_given_the_backends_own_links_naming_the_request(self):
        show_id = self.ready()
        row = self.row(show_id)
        video = wrapped._video(row)
        self.assertEqual(video["download_url"], video["url"])
        self.assertTrue(video["url"].startswith("https://api.example.test/wrapped/media/"))
        self.assertTrue(video["poster_url"].endswith("/poster.jpg"))
        self.assertNotIn(MI_FILES, json.dumps(video, default=str))
        self.assertEqual(self.mi.calls, [], "the status asks media-intel nothing")
        token = video["url"].split("/media/")[1].split("/")[0]
        self.assertEqual(signing.loads(token, salt=wrapped.MEDIA_SALT),
                         [str(row.pk), wrapped._show_mark(row.show_id), "video"])
        self.assertNotIn(show_id, json.dumps(signing.loads(token, salt=wrapped.MEDIA_SALT)),
                         "media-intel's show ID stays out of the member's link")
        self.assertIsNone(wrapped._video(self.row(show_id, show_id=None)))
        self.assertIsNone(wrapped.linked(token + "x", "video"))

    def test_the_share_page_policy_allows_media_intels_files_only_when_pinned(self):
        from community_chat import wrapped_public

        response = wrapped_public._harden(wrapped_public.HttpResponse())
        self.assertIn(f"media-src 'self' https://storage.googleapis.com {MI_BASE} {MI_FILES}",
                      response["Content-Security-Policy"])
        with self.settings(COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE="another"):
            response = wrapped_public._harden(wrapped_public.HttpResponse())
        self.assertNotIn(MI_FILES, response["Content-Security-Policy"])


class MemberViewTests(SimpleTestCase):
    def test_the_confirm_steps_queue_and_stage_show_in_the_status(self):
        people = request_row(state=State.CONFIRM, show={"state": "confirm", "candidates": [
            {"id": PERSON_A, "band": "strong", "chosen": True, "faces": [1, 2]}]})
        view, label = maker.member_view(people)
        self.assertEqual((view["confirm_step"], label, view["candidates"]), (None, None, []))
        photos = request_row(state=State.CONFIRM, show={
            "state": "review", "excluded": [ASSETS[1]], "not_queued": True,
            "photos": [{"id": ASSETS[0], "number": 4, "event": "Hack Night", "date": "2026-03", "shot": "solo"}]})
        view, label = maker.member_view(photos)
        self.assertEqual((view["confirm_step"], view["excluded_photos"], label),
                         (None, [], None))
        queued = request_row(state=State.QUEUED, show={"state": "queued", "queue": {
            "position": 3, "ahead": 2, "estimated_start_seconds": 1200, "estimated_ready_seconds": 1790}})
        view, label = maker.member_view(queued)
        self.assertEqual(view["queue"]["position"], 3)
        self.assertEqual(label, "Your Wrapped is on its way. About 30 minutes until it's ready.")
        making = request_row(state=State.MAKING, show={"state": "making", "stage": "character"})
        self.assertEqual(maker.member_view(making)[1], "Preparing your video…")

    def test_an_operator_request_has_no_show_fields(self):
        view, label = maker.member_view(request_row(maker="", state=State.QUEUED, show=None))
        self.assertEqual((view, label), ({"candidates": [], "photos": [], "excluded_photos": [],
                                          "confirm_step": None, "queue": None}, None))
        self.assertEqual(maker.member_view(None)[0]["candidates"], [])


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

    def test_old_photo_choice_and_thumbnail_endpoints_are_closed(self):
        user = type("Member", (), {"is_authenticated": True, "pk": 1})()
        submit = APIRequestFactory().post("/x/", {"include_photos": [ASSETS[0]], "make": True}, format="json")
        force_authenticate(submit, user=user)
        read = APIRequestFactory().get("/x/")
        force_authenticate(read, user=user)
        with patch.object(mi, "confirm_show") as confirm, patch.object(mi, "download") as fetch:
            result = views.WrappedConfirmView.as_view(throttle_classes=[])(submit)
            photo = views.WrappedPhotoView.as_view(throttle_classes=[])(read, number=2)
            self.assertEqual((result.status_code, photo.status_code), (410, 404))
            self.assertEqual(photo["Cache-Control"], "no-store")
            confirm.assert_not_called()
            fetch.assert_not_called()

    def test_requests_is_the_only_transport(self):
        self.assertIs(mi.requests, requests)


class DeployedSettingsTests(SimpleTestCase):
    """A release the production deploy accepts must be one the backend approves.

    Each case validates the release exactly as deploy.sh does, then starts the
    real settings module from those values and reads the backend's own gates:
    automatic shows, the approved matcher, and the camera-capture gate that
    every grant and ``wrapped.start`` require (``wrapped_capture.enabled``).
    None of them needs a bucket: finished videos stay in media-intel.
    """

    TOKEN = "mi_pat_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v"
    SHOWS = {
        "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED": "true",
        "MEDIA_INTEL_BASE_URL": MI_BASE,
        "MEDIA_INTEL_WORKSPACE_ID": MI_SETTINGS["MEDIA_INTEL_WORKSPACE_ID"],
        "MEDIA_INTEL_ACCESS_TOKEN": TOKEN,
        "COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE": MI_SETTINGS["MEDIA_INTEL_WORKSPACE_ID"],
        "COMMUNITY_CHAT_WRAPPED_AU_ORIGINS": MI_SETTINGS["COMMUNITY_CHAT_WRAPPED_AU_ORIGINS"],
    }
    # Every switch a member-facing launch needs, each set explicitly.
    LAUNCH = {**SHOWS, "COMMUNITY_CHAT_WRAPPED_ENABLED": "true", "COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED": "true"}

    def gates(self, release, host=None):
        """Validate ``release`` as deploy.sh does; return the backend's gates under it."""
        script = """
import json, os
from unittest.mock import patch
with patch('dotenv.load_dotenv', return_value=False), patch('socket.socket.connect', side_effect=AssertionError('No network')):
    from scripts.validate_wrapped_deploy_config import validate
    validate(dict(os.environ))
    import django
    django.setup()
    from community_chat import media_intel_shows as mi, wrapped_capture
    real_access = os.access
    # The verifier executable is installed only in the production image.
    with patch.object(wrapped_capture.os, 'access',
                      side_effect=lambda path, mode: path == wrapped_capture.VERIFIER or real_access(path, mode)):
        print(json.dumps({'shows': wrapped_capture.wrapped.maker.enabled(), 'matcher': mi.approved_matcher(),
                          'capture': wrapped_capture.enabled()}))
"""
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=root, check=False,
            env={"PATH": os.defpath, "APP_ENV": "test", "APP_RELEASE": "synthetic-settings-test", "DEBUG": "true",
                 "SECRET_KEY": "synthetic-settings-test", "DATABASE_URL": "sqlite:///:memory:",
                 "DJANGO_SETTINGS_MODULE": "mlai.settings", "DEFAULT_BACKEND_URL": MI_SETTINGS["DEFAULT_BACKEND_URL"],
                 **(host or {}), **release},
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_a_validated_release_turns_shows_on_and_approves_the_matcher(self):
        gates = self.gates(self.SHOWS)
        self.assertTrue(gates["shows"])
        self.assertTrue(gates["matcher"])

    def test_the_full_launch_release_opens_the_camera_capture_gate_without_a_bucket(self):
        self.assertNotIn("COMMUNITY_CHAT_WRAPPED_AU_BUCKET", self.LAUNCH)
        self.assertEqual(self.gates(self.LAUNCH), {"shows": True, "matcher": True, "capture": True})

    def test_capture_stays_closed_until_its_own_switches_are_released(self):
        # Shows alone, the reported gap: an approved matcher, but no camera grants or starts.
        for missing in ("COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED", "COMMUNITY_CHAT_WRAPPED_ENABLED"):
            with self.subTest(missing=missing):
                gates = self.gates({k: v for k, v in self.LAUNCH.items() if k != missing})
                self.assertTrue(gates["matcher"])
                self.assertFalse(gates["capture"])

    def test_a_dedicated_host_connection_is_the_one_the_pins_must_approve(self):
        dedicated_base, workspace = "https://wrapped-a.example.test", "workspace-a"
        host = {
            # What the backend reads from the host .env, and what deploy.sh reports about it.
            "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_BASE_URL": dedicated_base,
            "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_WORKSPACE_ID": workspace,
            "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ACCESS_TOKEN": "mi_pat_" + "d" * 43,
            "WRAPPED_HOST_DEDICATED_BASE_URL": dedicated_base,
            "WRAPPED_HOST_DEDICATED_WORKSPACE_ID": workspace,
            "WRAPPED_HOST_DEDICATED_TOKEN_SET": "1",
        }
        release = {**self.LAUNCH, "COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE": workspace,
                   "COMMUNITY_CHAT_WRAPPED_AU_ORIGINS": f"{MI_SETTINGS['DEFAULT_BACKEND_URL']},{dedicated_base}"}
        self.assertEqual(self.gates(release, host), {"shows": True, "matcher": True, "capture": True})
