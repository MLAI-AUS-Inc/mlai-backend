"""Plain unittest checks. No Django setup, database or live network."""
from __future__ import annotations

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from integrations.services import luma_event_writer as writer

CALENDAR = {"id": writer.CALENDAR_ID, "slug": "australian-ai", "launch_status": "launched"}
START = "2030-01-15T18:15:00+11:00"
SAME_START = "2030-01-15T07:15:00.000Z"
CUTOFF = "2030-01-13T07:15:00Z"
EVENT_ID = "evt-synthetic"
TICKET = {
    "name": "Standard", "type": "paid", "currency": "aud", "cents": 2460, "max_capacity": 60,
    "valid_end_at": CUTOFF, "require_approval": True, "is_hidden": False, "is_flexible": False,
}
PAYLOAD = {
    "name": "MLAI Test meetup", "slug": "mlai-test", "start_at": START, "end_at": "2030-01-15T09:00:00Z",
    "timezone": "Australia/Melbourne", "geo_address_json": {"type": "manual", "address": "Venue, CBD"},
    "location_visibility": "guests-only", "visibility": "private", "registration_open": False,
    "show_guest_list": False, "can_register_for_multiple_tickets": False, "max_capacity": 70,
    "reminders_disabled": False, "waitlist_status": "disabled", "feedback_email": {"enabled": True},
    "confirmation_email_md": "See you there", "pending_approval_email_md": "Your request is pending",
    "cover_url": "https://images.lumacdn.com/api-uploads/xx/cover.png",
    "description_md": (
        "![The talk](https://images.lumacdn.com/api-uploads/xx/talk.gif)\n\n"
        "- Get Roo Points discounts on [Chat](https://chat.mlai.au/)"
    ),
    "ticket_types": [
        TICKET, {**TICKET, "name": "Early Bird", "cents": 1460, "max_capacity": 10},
        {**TICKET, "name": "Late Bird", "cents": 3460, "valid_end_at": None, "valid_start_at": CUTOFF},
    ],
    "registration_questions": [
        {"id": "age", "label": "Under 18?", "question_type": "select", "required": True, "options": ["Yes", "No"]},
        {"id": "food", "label": "Diet?", "question_type": "select", "required": True,
         "options": ["None", "Vegan"], "multiple": True},
        {"id": "opt", "label": "Email news?", "question_type": "agree-check", "required": False},
    ],
}


def reply(body, status=200):
    response = Mock(status_code=status)
    response.json.return_value = copy.deepcopy(body)
    return response


def event(**overrides):
    result = copy.deepcopy(PAYLOAD)
    result.pop("ticket_types")
    del result["geo_address_json"]["type"]
    result["url"] = "https://luma.com/" + result.pop("slug")
    result["description_md"] = result["description_md"].replace(
        "/api-uploads", "/cdn-cgi/image/format=auto,anim=false,width=800/api-uploads"
    ).replace("- Get", "*   Get") + "\n"
    result.update(id=EVENT_ID, start_at=SAME_START, access="manage", platform="luma", calendar_id=writer.CALENDAR_ID)
    result.update(overrides)
    return result


def tickets():
    return [{**ticket, "id": f"ttype-{i}"} for i, ticket in enumerate(PAYLOAD["ticket_types"])]


class LumaWriterTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch.object(writer.requests, "request"))
        self.settings = SimpleNamespace(
            LUMA_AUSTRALIAN_AI_API_KEY="primary-fixture",
            LUMA_API_KEY="legacy-fixture",
            LUMA_BASE_URL="https://ignored.invalid",
        )
        self.enterContext(patch.object(writer, "settings", self.settings))
        self.writer = writer.LumaWriter()

    def test_no_legacy_fallback(self):
        self.settings.LUMA_AUSTRALIAN_AI_API_KEY = " "
        with self.assertRaises(writer.WriterError):
            writer.LumaWriter()
        self.http.assert_not_called()

    def test_wrong_calendar_cannot_write_or_keep_stale_verified_state(self):
        self.http.side_effect = [
            reply(CALENDAR), reply({**CALENDAR, "slug": "wrong"}), reply({**CALENDAR, "id": "cal-other"}),
            reply({**CALENDAR, "launch_status": "archived"}),
        ]
        self.writer.verify_calendar()
        for operation in (self.writer.verify_calendar, lambda: self.writer.create(PAYLOAD),
                          lambda: self.writer.publish(EVENT_ID)):
            with self.assertRaises(writer.WriterError):
                operation()
        self.assertEqual([call.args[0] for call in self.http.call_args_list], ["GET"] * 4)

    def test_private_closed_to_verified_public_and_open(self):
        self.http.side_effect = [
            reply(CALENDAR), reply({"entries": [], "has_more": False}), reply({"id": EVENT_ID}),
            reply(event()), reply({"entries": tickets()}), reply({}),
            reply(event(visibility="public", registration_open=True, require_approval=True)), reply({"entries": tickets()}),
        ]
        self.writer.verify_calendar()
        self.assertFalse(self.writer.find_duplicate(PAYLOAD))
        self.assertEqual(self.writer.create(PAYLOAD), EVENT_ID)
        self.assertEqual(self.writer.verify(EVENT_ID, PAYLOAD), [])
        self.writer.publish(EVENT_ID)
        self.assertEqual(self.writer.verify(EVENT_ID, PAYLOAD, published=True), [])
        calls = self.http.call_args_list
        self.assertEqual(len(calls), 8)
        for call in calls:
            self.assertTrue(call.args[1].startswith("https://public-api.luma.com/v1/"))
            self.assertEqual(call.kwargs["headers"], {"x-luma-api-key": "primary-fixture"})
            self.assertIs(call.kwargs["allow_redirects"], False)
            self.assertEqual(call.kwargs["timeout"], (3, 6))
        self.assertEqual(calls[2].args, ("POST", "https://public-api.luma.com/v1/events/create"))
        self.assertEqual(calls[2].kwargs["json"], PAYLOAD)
        self.assertEqual(calls[4].kwargs["params"], {"event_id": EVENT_ID, "include_hidden": "true"})
        self.assertEqual(calls[5].args, ("POST", "https://public-api.luma.com/v1/events/update"))
        self.assertEqual(calls[5].kwargs["json"], {
            "event_id": EVENT_ID, "visibility": "public", "registration_open": True, "suppress_email": True,
        })

    def test_published_approval_must_also_be_verified_on_the_event(self):
        opened = event(visibility="public", registration_open=True, require_approval=False)
        self.assertEqual(writer._mismatches(opened, PAYLOAD, True), ["require_approval"])

    def test_never_creates_open_or_public(self):
        for changes in ({"visibility": "public"}, {"registration_open": True}, {"registration_open": 0}):
            with self.assertRaises(writer.WriterError):
                self.writer.create({**PAYLOAD, **changes})
        self.http.assert_not_called()

    def test_private_duplicate_with_normalized_name_and_local_time_on_second_page(self):
        self.http.side_effect = [
            reply(CALENDAR),
            reply({"entries": [event(start_at="2030-01-15T07:14:59Z")], "has_more": True, "next_cursor": "more"}),
            reply({"entries": [event(name="  mlai  TEST   MEETUP  ")], "has_more": False}),
        ]
        self.assertTrue(self.writer.find_duplicate(PAYLOAD))
        self.assertEqual(self.http.call_args.kwargs["params"]["pagination_cursor"], "more")
        self.assertNotIn("visibility", self.http.call_args.kwargs["params"])

    def test_partial_or_invalid_calendar_never_looks_free(self):
        partial = {"entries": [], "has_more": True, "next_cursor": "again"}
        for pages in (
            [{}], [{"entries": [], "has_more": 0}], [{"entries": [], "has_more": True}],
            [partial, partial], [{**partial, "next_cursor": str(i)} for i in range(writer._MAX_PAGES)],
            [{"entries": [event(start_at="2030-01-15T07:15:00")], "has_more": False}],
        ):
            with self.subTest(pages=pages):
                self.http.side_effect = [reply(CALENDAR), *map(reply, pages)]
                with self.assertRaises(writer.WriterError):
                    writer.LumaWriter().find_duplicate(PAYLOAD)

    def test_uncertain_create_does_not_retry_or_expose_provider_details(self):
        malformed = reply(None)
        malformed.json.side_effect = ValueError("secret-fixture")
        for result in (
            requests.Timeout("secret-fixture"), reply("secret-fixture", 307), reply("secret-fixture", 429),
            reply("secret-fixture", 500), malformed, reply({"id": "https://secret-fixture.invalid"}), reply([]),
        ):
            self.http.reset_mock()
            self.http.side_effect = [reply(CALENDAR), result]
            with self.assertRaises(writer.WriterError) as failure:
                writer.LumaWriter().create(PAYLOAD)
            self.assertNotIn("secret-fixture", str(failure.exception))
            self.assertEqual(self.http.call_count, 2)

    def test_wrong_event_or_view_only_stops_before_ticket_lookup(self):
        for overrides in ({"calendar_id": "cal-other"}, {"id": "evt-other"}, {"platform": "external"},
                          {"access": "view"}, {"access": None}):
            self.http.side_effect = [reply(CALENDAR), reply(event(**overrides))]
            self.assertEqual(writer.LumaWriter().verify(EVENT_ID, PAYLOAD), ["identity"])

    def test_privacy_schedule_copy_images_opt_in_and_feedback_readback(self):
        for name, value in (
            ("visibility", "public"), ("registration_open", True), ("show_guest_list", 0),
            ("waitlist_status", "enabled"), ("max_capacity", 200), ("start_at", "2030-01-15"),
            ("location_visibility", "public"), ("can_register_for_multiple_tickets", True),
            ("geo_address_json", None), ("feedback_email", {"enabled": 1}), ("confirmation_email_md", ""),
            ("pending_approval_email_md", "other"), ("reminders_disabled", True), ("cover_url", None),
            ("url", "https://elsewhere.invalid/mlai-test"),
            ("description_md", PAYLOAD["description_md"].replace("talk.gif", "other.gif")),
            ("description_md", PAYLOAD["description_md"].replace("chat.mlai.au", "example.invalid")),
            ("registration_questions", [{**q, "required": True} for q in PAYLOAD["registration_questions"]]),
            ("registration_questions", [{**q, "multiple": False} for q in PAYLOAD["registration_questions"]]),
        ):
            with self.subTest(field=name):
                self.http.side_effect = [reply(CALENDAR), reply(event(**{name: value})), reply({"entries": tickets()})]
                self.assertEqual(writer.LumaWriter().verify(EVENT_ID, PAYLOAD), ["slug" if name == "url" else name])

    def test_wrong_ticket_terms_order_or_inventory(self):
        bad_rows = [tickets()[1:], list(reversed(tickets())), [*tickets(), {"name": "extra"}]]
        for changes in (
            {"cents": 1460}, {"valid_end_at": "2030-01-13"}, {"currency": "usd"}, {"is_flexible": True},
            {"require_approval": 1}, {"max_capacity": None}, {"type": "free"}, {"is_hidden": True},
        ):
            bad_rows.append([{**tickets()[0], **changes}, *tickets()[1:]])
        for rows in bad_rows:
            self.http.side_effect = [reply(CALENDAR), reply(event()), reply({"entries": rows})]
            self.assertEqual(writer.LumaWriter().verify(EVENT_ID, PAYLOAD), ["ticket_types"])
