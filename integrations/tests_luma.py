from __future__ import annotations

import base64
import csv
import io
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from integrations.services.luma import (
    LumaAPIError,
    LumaAttendeeReportService,
    LumaConfigurationError,
)
from roo.models import PointsAdmin


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, headers, params, timeout):
        call = {
            "path": urlparse(url).path,
            "headers": dict(headers),
            "params": dict(params),
            "timeout": timeout,
        }
        self.calls.append(call)
        result = self.handler(call["path"], call["params"])
        if isinstance(result, FakeResponse):
            return result
        return FakeResponse(result)


class LumaAttendeeReportServiceTests(SimpleTestCase):
    def test_paginates_events_and_guests(self):
        def handler(path, params):
            if path == "/v1/calendar/list-events":
                if params.get("pagination_cursor") == "page-2":
                    return {
                        "entries": [
                            {
                                "id": "evt-2",
                                "name": "Second",
                                "start_at": "2026-04-20T08:00:00Z",
                                "end_at": "2026-04-20T10:00:00Z",
                            }
                        ],
                        "has_more": False,
                    }
                return {
                    "entries": [
                        {
                            "id": "future",
                            "name": "Future",
                            "start_at": "2026-05-05T08:00:00Z",
                            "end_at": "2026-05-05T10:00:00Z",
                        },
                        {
                            "id": "evt-1",
                            "name": "First",
                            "start_at": "2026-04-29T08:00:00Z",
                            "end_at": "2026-04-29T10:00:00Z",
                        },
                    ],
                    "has_more": True,
                    "next_cursor": "page-2",
                }
            if path == "/v1/event/get-guests":
                if params.get("pagination_cursor") == "guest-page-2":
                    return {"entries": [{"guest": {"id": "gst-2"}}], "has_more": False}
                return {
                    "entries": [{"guest": {"id": "gst-1"}}],
                    "has_more": True,
                    "next_cursor": "guest-page-2",
                }
            raise AssertionError(path)

        session = FakeSession(handler)
        service = LumaAttendeeReportService(api_key="key", base_url="https://luma.test", session=session)
        now = datetime(2026, 5, 4, 12, 0, tzinfo=ZoneInfo("Australia/Melbourne"))

        events = service.get_recent_ended_events(count=2, now=now)
        guests = service.list_guests(event_id="evt-1")

        self.assertEqual([event["id"] for event in events], ["evt-1", "evt-2"])
        self.assertEqual([guest["guest"]["id"] for guest in guests], ["gst-1", "gst-2"])
        self.assertEqual(session.calls[0]["headers"]["x-luma-api-key"], "key")
        self.assertTrue(
            any(
                call["path"] == "/v1/event/get-guests"
                and call["params"].get("pagination_cursor") == "guest-page-2"
                for call in session.calls
            )
        )

    def test_lists_complete_catalogue_and_reads_detailed_ticket_orders(self):
        def handler(path, params):
            if path == "/v1/calendars/events/list":
                return {
                    "entries": [{
                        "id": "evt-future",
                        "name": "Future paid event",
                        "start_at": "2026-08-20T08:00:00Z",
                    }],
                    "has_more": False,
                }
            if path == "/v1/events/guests/get":
                self.assertEqual(params["event_id"], "evt-future")
                self.assertEqual(params["id"], "buyer@example.com")
                return {
                    "id": "gst-future",
                    "event_ticket_orders": [{
                        "id": "order-future",
                        "amount": 12900,
                        "currency": "aud",
                        "is_captured": True,
                        "amount_refunded": 0,
                    }],
                }
            raise AssertionError(path)

        service = LumaAttendeeReportService(
            api_key="key",
            base_url="https://luma.test",
            session=FakeSession(handler),
        )

        events = service.list_all_events()
        guest = service.get_guest(
            event_id="evt-future",
            identifier="buyer@example.com",
        )

        self.assertEqual([event["id"] for event in events], ["evt-future"])
        self.assertEqual(guest["event_ticket_orders"][0]["id"], "order-future")

    def test_lists_only_allowlisted_public_upcoming_events(self):
        def handler(path, params):
            self.assertEqual(path, "/v1/calendars/events/list")
            self.assertEqual(params["access"], ["manage", "view"])
            self.assertEqual(params["platforms"], ["luma", "external"])
            if params.get("pagination_cursor") == "page-2":
                return {
                    "entries": [
                        {
                            "id": "evt-later",
                            "platform": "luma",
                            "access": "view",
                            "name": "Later event",
                            "url": "https://lu.ma/later",
                            "start_at": "2026-05-08T08:00:00Z",
                            "end_at": "2026-05-08T10:00:00Z",
                            "timezone": "Australia/Melbourne",
                            "visibility": "public",
                            "meeting_url": "https://meet.example/private",
                            "registration_questions": [{"label": "Private"}],
                        },
                        {
                            "id": "evt-sooner",
                            "platform": "luma",
                            "access": "manage",
                            "name": "Sooner event",
                            "url": "https://lu.ma/sooner",
                            "start_at": "2026-05-06T08:00:00Z",
                            "end_at": "2026-05-06T09:00:00Z",
                            "timezone": "Australia/Melbourne",
                            "visibility": "public",
                            "geo_address_json": {"address": "Hidden"},
                        },
                    ],
                    "has_more": False,
                }
            return {
                "entries": [
                    {
                        "id": "evt-private",
                        "name": "Private event",
                        "url": "https://lu.ma/private",
                        "start_at": "2026-05-05T08:00:00Z",
                        "end_at": "2026-05-05T09:00:00Z",
                        "timezone": "Australia/Melbourne",
                        "visibility": "private",
                    },
                    {
                        "id": "evt-insecure",
                        "name": "Insecure event",
                        "url": "http://example.com/event",
                        "start_at": "2026-05-05T08:00:00Z",
                        "end_at": "2026-05-05T09:00:00Z",
                        "timezone": "Australia/Melbourne",
                        "visibility": "public",
                    },
                ],
                "has_more": True,
                "next_cursor": "page-2",
            }

        session = FakeSession(handler)
        service = LumaAttendeeReportService(
            api_key="key",
            base_url="https://luma.test",
            session=session,
        )
        now = datetime(2026, 5, 4, 12, 0, tzinfo=ZoneInfo("Australia/Melbourne"))

        events = service.list_upcoming_events(now=now, limit=2)

        self.assertEqual(
            events,
            [
                {
                    "id": "evt-sooner",
                    "mlai_managed": True,
                    "cover_url": "",
                    "name": "Sooner event",
                    "url": "https://lu.ma/sooner",
                    "start_at": "2026-05-06T08:00:00Z",
                    "end_at": "2026-05-06T09:00:00Z",
                    "timezone": "Australia/Melbourne",
                    "description": "",
                },
                {
                    "id": "evt-later",
                    "mlai_managed": False,
                    "cover_url": "",
                    "name": "Later event",
                    "url": "https://lu.ma/later",
                    "start_at": "2026-05-08T08:00:00Z",
                    "end_at": "2026-05-08T10:00:00Z",
                    "timezone": "Australia/Melbourne",
                    "description": "",
                },
            ],
        )
        self.assertEqual(session.calls[0]["params"]["sort_direction"], "asc")
        self.assertEqual(session.calls[0]["params"]["status"], "approved")
        self.assertIn("after", session.calls[0]["params"])
        self.assertEqual(session.calls[1]["params"]["pagination_cursor"], "page-2")

    def test_complete_calendar_includes_listed_and_external_events_beyond_ten(self):
        now = datetime(2026, 9, 1, tzinfo=ZoneInfo("UTC"))
        def event(index, **extra):
            return {"id": f"evt-{index}", "name": f"Community event {index}",
                    "url": f"https://events.example/{index}", "timezone": "Australia/Melbourne",
                    "start_at": f"2026-10-{index:02}T00:00:00Z", "end_at": f"2026-10-{index:02}T02:00:00Z",
                    "visibility": "public", "access": "view", "platform": "external", **extra}
        def handler(path, params):
            self.assertEqual(path, "/v1/calendars/events/list")
            self.assertEqual(params["access"], ["manage", "view"])
            self.assertEqual(params["platforms"], ["luma", "external"])
            if not params.get("pagination_cursor"):
                return {"entries": [event(i, access="manage", platform="luma") for i in range(1, 11)],
                        "has_more": True, "next_cursor": "remaining"}
            return {"entries": [event(10), event(11), event(12), event(13, visibility="private"),
                                event(14, visibility="members-only"), event(15, visibility=None)], "has_more": False}
        session = FakeSession(handler)
        events = LumaAttendeeReportService(api_key="test", session=session).list_upcoming_events(now=now)
        self.assertEqual([e["id"] for e in events], [f"evt-{i}" for i in range(1, 13)])
        self.assertEqual(len(session.calls), 2)
        self.assertNotIn("access", events[-1])

    def test_incomplete_calendar_pagination_is_not_returned_as_complete(self):
        for page in ({}, {"entries": [], "has_more": True},
                     {"entries": [], "has_more": True, "next_cursor": "repeated"}):
            with self.subTest(page=page):
                service = LumaAttendeeReportService(api_key="test", session=FakeSession(lambda *_: page))
                with self.assertRaises(LumaAPIError):
                    service.list_upcoming_events()

    def test_calendar_page_budget_fails_instead_of_silently_truncating(self):
        calls = []
        def handler(*_):
            calls.append(True)
            return {"entries": [], "has_more": True, "next_cursor": str(len(calls))}
        service = LumaAttendeeReportService(api_key="test", session=FakeSession(handler))
        with self.assertRaisesRegex(LumaAPIError, "budget"):
            service.list_upcoming_events()
        self.assertEqual(len(calls), 10)

    def test_upcoming_events_requires_a_configured_key(self):
        service = LumaAttendeeReportService(api_key="")

        with self.assertRaisesRegex(LumaConfigurationError, "LUMA_API_KEY"):
            service.list_upcoming_events()

    def test_selects_ended_events_for_melbourne_date(self):
        def handler(path, params):
            self.assertEqual(path, "/v1/calendar/list-events")
            return {
                "entries": [
                    {
                        "id": "evt-target",
                        "name": "April 29 Event",
                        "start_at": "2026-04-28T23:30:00Z",
                        "end_at": "2026-04-29T02:00:00Z",
                    },
                    {
                        "id": "evt-old",
                        "name": "April 28 Event",
                        "start_at": "2026-04-28T08:00:00Z",
                        "end_at": "2026-04-28T10:00:00Z",
                    },
                ],
                "has_more": False,
            }

        service = LumaAttendeeReportService(
            api_key="key",
            base_url="https://luma.test",
            session=FakeSession(handler),
        )
        now = datetime(2026, 5, 4, 12, 0, tzinfo=ZoneInfo("Australia/Melbourne"))

        events = service.get_ended_events_for_date(date(2026, 4, 29), count=1, now=now)

        self.assertEqual([event["id"] for event in events], ["evt-target"])

    def test_builds_report_summary_and_base64_csv(self):
        def handler(path, params):
            if path == "/v1/calendar/list-events":
                return {
                    "entries": [
                        {
                            "id": "evt-1",
                            "name": "MLAI Demo Night",
                            "url": "https://luma.test/demo",
                            "start_at": "2026-04-29T08:00:00Z",
                            "end_at": "2026-04-29T10:00:00Z",
                        }
                    ],
                    "has_more": False,
                }
            if path == "/v1/event/get-guests":
                return {
                    "entries": [
                        {
                            "guest": {
                                "id": "gst-1",
                                "user_name": "Ada Lovelace",
                                "user_email": "ada@example.com",
                                "approval_status": "approved",
                                "registered_at": "2026-04-28T01:00:00Z",
                                "event_tickets": [
                                    {
                                        "id": "ticket-1",
                                        "name": "General",
                                        "checked_in_at": "2026-04-29T08:45:00Z",
                                    }
                                ],
                                "registration_answers": [
                                    {"label": "Dietary", "answer": ["Vegetarian", "No nuts"]},
                                    {
                                        "label": "Company",
                                        "question_type": "company",
                                        "answer_company": "Analytical Engines",
                                        "answer_job_title": "Founder",
                                    },
                                ],
                            }
                        }
                    ],
                    "has_more": False,
                }
            raise AssertionError(path)

        service = LumaAttendeeReportService(
            api_key="key",
            base_url="https://luma.test",
            session=FakeSession(handler),
        )
        report = service.build_attendee_report(event_count=1, include_csv=True)

        event = report["events"][0]
        self.assertEqual(report["total_guest_count"], 1)
        self.assertEqual(event["guest_count"], 1)
        self.assertEqual(event["checked_in_count"], 1)
        self.assertEqual(event["csv"]["filename"], "luma-mlai-2026-04-29-mlai-demo-night.csv")

        csv_content = base64.b64decode(event["csv"]["content_base64"]).decode("utf-8")
        rows = list(csv.DictReader(io.StringIO(csv_content)))
        self.assertEqual(rows[0]["email"], "ada@example.com")
        self.assertEqual(rows[0]["ticket_names"], "General")
        self.assertEqual(rows[0]["question: Dietary"], "Vegetarian; No nuts")
        self.assertEqual(rows[0]["question: Company"], "Analytical Engines - Founder")


class LumaAttendeeReportViewTests(APITestCase):
    def setUp(self):
        self.url = reverse("luma_attendee_report")
        self.admin_slack_id = "ULUMAADMIN"
        self.committee_slack_id = "ULUMACOMMITTEE"
        self.partner_slack_id = "ULUMAPARTNER"
        self.portfolio_slack_id = "ULUMAPORTFOLIO"
        self.inactive_slack_id = "ULUMAINACTIVE"
        PointsAdmin.objects.create(slack_user_id=self.admin_slack_id, role="admin", is_active=True)
        PointsAdmin.objects.create(slack_user_id=self.committee_slack_id, role="committee", is_active=True)
        PointsAdmin.objects.create(slack_user_id=self.partner_slack_id, role="partner", is_active=True)
        PointsAdmin.objects.create(slack_user_id=self.portfolio_slack_id, role="portfolio_lead", is_active=True)
        PointsAdmin.objects.create(slack_user_id=self.inactive_slack_id, role="admin", is_active=False)

    @patch("core.permissions.HasRooApiKey.has_permission", return_value=True)
    def test_allowed_roles_can_get_luma_report(self, mock_permission):
        captured = []

        class FakeService:
            def build_attendee_report(self, **kwargs):
                captured.append(kwargs)
                return {"events": [], "total_guest_count": 0}

        with patch("integrations.api_views_luma.LumaAttendeeReportService", return_value=FakeService()):
            for slack_id in [self.admin_slack_id, self.committee_slack_id, self.partner_slack_id]:
                response = self.client.get(self.url, {"slack_user_id": slack_id})
                self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(len(captured), 3)
        self.assertTrue(all(call["include_csv"] is False for call in captured))

    @patch("core.permissions.HasRooApiKey.has_permission", return_value=True)
    def test_denied_roles_do_not_call_luma(self, mock_permission):
        fake_service = SimpleNamespace(build_attendee_report=lambda **kwargs: self.fail("should not call Luma"))

        with patch("integrations.api_views_luma.LumaAttendeeReportService", return_value=fake_service):
            for slack_id in ["UNOTADMIN", self.portfolio_slack_id, self.inactive_slack_id]:
                response = self.client.get(self.url, {"slack_user_id": slack_id})
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(LUMA_API_KEY="")
    @patch("core.permissions.HasRooApiKey.has_permission", return_value=True)
    def test_missing_luma_key_returns_configuration_error(self, mock_permission):
        response = self.client.get(self.url, {"slack_user_id": self.admin_slack_id})

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn("LUMA_API_KEY", response.data["error"])

    @patch("core.permissions.HasRooApiKey.has_permission", return_value=True)
    def test_query_params_are_passed_to_service(self, mock_permission):
        captured = []

        class FakeService:
            def build_attendee_report(self, **kwargs):
                captured.append(kwargs)
                return {"events": [], "total_guest_count": 0}

        with patch("integrations.api_views_luma.LumaAttendeeReportService", return_value=FakeService()):
            response = self.client.get(
                self.url,
                {
                    "slack_user_id": self.admin_slack_id,
                    "event_count": "99",
                    "event_date": "2026-04-29",
                    "approval_status": "approved",
                    "include_csv": "true",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(captured[0]["event_count"], 10)
        self.assertEqual(captured[0]["event_date"], date(2026, 4, 29))
        self.assertEqual(captured[0]["approval_status"], "approved")
        self.assertTrue(captured[0]["include_csv"])


@override_settings(LUMA_AUSTRALIAN_AI_API_KEY="new", LUMA_API_KEY="old")
class CommunityLumaServiceTests(SimpleTestCase):
    """Verify public cards and private reads against different calendar access."""

    def setUp(self):
        self.calls = []
        self.catalogues = {
            "new": [
                self.listing("shared", "view"),
                self.listing("both", "manage"),
                self.listing("listed", "view"),
                self.listing("hidden", "view"),
            ],
            "old": [
                self.listing("shared", "manage", name="Legacy name"),
                self.listing("both", "manage"),
                self.listing("legacy", "manage", start_at="2026-03-01T05:00:00Z"),
                self.listing("hidden", "view", visibility="private"),
            ],
        }
        self.service = LumaAttendeeReportService(session=self)

    @staticmethod
    def listing(event_id, access, **changes):
        return {
            "id": event_id, "name": event_id, "url": f"https://luma.com/{event_id}",
            "access": access, "platform": "luma", "visibility": "public",
            "start_at": "2026-03-01T23:00:00Z", "end_at": "2026-03-02T03:00:00Z",
            "timezone": "Australia/Melbourne", "meeting_url": "https://example.invalid/private",
            **changes,
        }

    def get(self, url, headers, params, timeout):
        key = headers["x-luma-api-key"]
        self.calls.append((key, params.get("event_id")))
        if url.endswith("/calendars/events/list"):
            return FakeResponse({"entries": self.catalogues[key], "has_more": False})
        if url.endswith("/events/guests/get"):
            return FakeResponse({"id": "detailed"})
        self.assertTrue(url.endswith("/event/get-guests"))
        return FakeResponse({"entries": [{"guest": {"id": "guest"}}], "has_more": False})

    def test_primary_metadata_legacy_management_and_most_restrictive_visibility(self):
        events = self.service.list_upcoming_events(now=datetime(2026, 1, 1))
        self.assertEqual([e["id"] for e in events], ["legacy", "shared", "both", "listed"])
        self.assertEqual(events[1]["name"], "shared")
        self.assertTrue(events[1]["mlai_managed"])
        self.assertFalse(events[-1]["mlai_managed"])
        self.assertNotIn("meeting_url", repr(events))
        self.assertEqual(self.calls, [("new", None), ("old", None)])
        self.assertEqual(self.service.list_upcoming_events(now=datetime(2026, 1, 1), limit=1), events[:1])

    def test_private_reports_dedupe_and_route_to_one_manager(self):
        with patch("integrations.services.luma._local_now_utc",
                   return_value=datetime(2026, 4, 1, tzinfo=ZoneInfo("UTC"))):
            report = self.service.build_attendee_report(event_count=10, event_date=date(2026, 3, 2))
        self.assertEqual([e["event_id"] for e in report["events"]], ["both", "shared"])
        self.assertEqual(report["total_guest_count"], 2)
        self.assertEqual(self.calls, [("new", None), ("old", None), ("new", "both"), ("old", "shared")])
        self.assertEqual({e["id"] for e in self.service.list_all_events()}, {"shared", "both", "legacy"})
        self.service.get_guest(event_id="legacy", identifier="one")
        self.assertEqual(self.calls[-1], ("old", "legacy"))
        with self.assertRaises(LumaAPIError):
            self.service.list_guests(event_id="listed")
        self.assertEqual(len(self.calls), 5)

    def test_monthly_attendance_reads_selected_managed_events_once(self):
        self.catalogues["new"].append(self.listing("ongoing", "manage", end_at="2026-04-02T00:00:00Z"))
        records = self.service.collect_ended_event_attendance(
            now=datetime(2026, 4, 1), event_ids=["both", "shared", "listed", "ongoing"],
        )
        self.assertEqual([r["event"]["id"] for r in records], ["both", "shared"])
        self.assertEqual([r["registration_count"] for r in records], [1, 1])
        self.assertEqual([r["checked_in_count"] for r in records], [0, 0])
        self.assertEqual(self.calls, [("new", None), ("old", None), ("new", "both"), ("old", "shared")])

    def test_merged_ended_event_cursor_handles_ties_and_new_insertions(self):
        now = datetime(2026, 4, 1)
        first = self.service.list_ended_events(now=now, limit=1)
        self.assertEqual([row["id"] for row in first["events"]], ["both"])
        self.assertTrue(first["has_more"])
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        self.catalogues["new"].append(self.listing(
            "inserted", "manage", start_at="2026-03-03T00:00:00Z", end_at="2026-03-04T00:00:00Z",
        ))
        second = LumaAttendeeReportService(session=self).list_ended_events(now=now, cursor=cursor)
        self.assertEqual([row["id"] for row in second["events"]], ["shared", "legacy"])
        self.assertFalse(second["has_more"])
        self.assertIsNone(second["next_cursor"])
        for invalid in ("old-provider-page", cursor + "x", "x" * 1025):
            with self.subTest(cursor=invalid), self.assertRaises(LumaAPIError) as error:
                LumaAttendeeReportService(session=self).list_ended_events(cursor=invalid)
            self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(self.calls, [("new", None), ("old", None)] * 2)

    def test_connected_account_attendance_uses_its_own_provider_cursor(self):
        def handler(path, params):
            if path == "/v1/event/get-guests":
                return {"entries": [{"guest": {"checked_in_at": "2026-03-02T00:00:00Z"}}], "has_more": False}
            self.assertEqual(path, "/v1/calendar/list-events")
            if not params.get("pagination_cursor"):
                return {"entries": [], "has_more": True, "next_cursor": "provider-page"}
            self.assertEqual(params["pagination_cursor"], "provider-page")
            return {"entries": [self.listing("founder", "manage")], "has_more": False}
        session = FakeSession(handler)
        service = LumaAttendeeReportService(api_key="founder", session=session)
        records = service.collect_ended_event_attendance(now=datetime(2026, 4, 1))
        self.assertEqual([row["checked_in_count"] for row in records], [1])
        self.assertEqual([call["headers"]["x-luma-api-key"] for call in session.calls], ["founder"] * 3)

    def test_explicit_key_never_combines_with_community_keys(self):
        self.catalogues["founder"] = [self.listing("private-account", "manage")]
        events = LumaAttendeeReportService(api_key="founder", session=self).list_upcoming_events(
            now=datetime(2026, 1, 1))
        self.assertEqual([event["id"] for event in events], ["private-account"])
        for key in (None, ""):
            service = LumaAttendeeReportService(api_key=key, session=self)
            with self.assertRaises(LumaConfigurationError):
                service.list_upcoming_events()
            with self.assertRaises(LumaConfigurationError):
                service.list_guests(event_id="shared")
        self.assertEqual(self.calls, [("founder", None)])

    @override_settings(LUMA_API_KEY=" new ")
    def test_duplicate_key_does_not_scan_twice(self):
        service = LumaAttendeeReportService(session=self)
        service.list_upcoming_events(now=datetime(2026, 1, 1))
        self.assertEqual(self.calls, [("new", None)])

    @override_settings(LUMA_AUSTRALIAN_AI_API_KEY="")
    def test_legacy_only_rollback_keeps_current_guest_path(self):
        service = LumaAttendeeReportService(session=self)
        service.list_guests(event_id="legacy")
        self.assertEqual(self.calls, [("old", "legacy")])

    @override_settings(LUMA_LEGACY_SYNC_ENABLED=False)
    def test_disconnecting_legacy_drops_its_events_and_guest_authority(self):
        service = LumaAttendeeReportService(session=self)
        self.assertEqual([row["id"] for row in service.list_all_events()], ["both"])
        with self.assertRaises(LumaAPIError):
            service.list_guests(event_id="shared")
        self.assertEqual(self.calls, [("new", None)])

    def test_second_calendar_error_does_not_leave_any_partial_routes(self):
        with patch.object(self.service._sources[1], "_get", side_effect=LumaAPIError("offline")):
            with self.assertRaises(LumaAPIError):
                self.service.list_all_events()
            with self.assertRaises(LumaAPIError):
                self.service.list_guests(event_id="both")
            with self.assertRaises(LumaAPIError):
                self.service.list_upcoming_events()
        self.assertEqual(self.calls, [("new", None)] * 3)

    def test_incomplete_guest_pagination_cannot_remove_registrations(self):
        for page in ({}, {"entries": [{}]}, {"entries": None, "has_more": False},
                     {"entries": [], "has_more": True},
                     {"entries": [], "has_more": True, "next_cursor": "loop"}):
            service = LumaAttendeeReportService(api_key="old", session=FakeSession(lambda *_: page))
            with self.subTest(page=page), self.assertRaises(LumaAPIError):
                service.list_guests(event_id="shared")
