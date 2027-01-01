"""Exercise the real service/role/DM boundary and full draft readback without a DB."""
from copy import deepcopy
from datetime import datetime, timezone
import re
from unittest.mock import Mock, patch

import requests
from django.core.cache.backends.locmem import LocMemCache
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIRequestFactory

from integrations.api_views_event_setup import LumaEventSetupView
from integrations.services import luma_event_setup as setup
from integrations.services import luma_event_playbook as playbook
from integrations.services.luma_event_writer import CALENDAR_ID

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
BRIEF = {
    "name": "AI Demo Night", "summary": "Build a working demo with other local founders.",
    "venue": "Example Hall, 123 Example St, Melbourne", "capacity": 210,
    "start_at": "2030-01-14T18:15", "end_at": "2030-01-14T19:45",
    "speaker": "A local founder", "agenda": "Welcome, demos and questions",
}
COVER = "https://images.lumacdn.com/test/cover.jpg"
GIF = "https://images.lumacdn.com/test/banner.gif"


@override_settings(
    ROO_API_KEY="isolated-test", INTERNAL_API_KEY="internal-test", MLAI_API_KEY="legacy-test",
    ROO_LUMA_EVENT_SETUP_ENABLED=True, COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TMLAI",
    LUMA_AUSTRALIAN_AI_API_KEY="australian-test", ROO_EVENT_PERKS_AUTO="on",
    ROO_EVENT_DISCOUNTS_ENABLED=True, ROO_EVENT_DISCOUNT_WORKER_ENABLED=True,
)
class EventSetupTest(SimpleTestCase):
    def setUp(self):
        self.cache = LocMemCache("event-setup", {})
        self.cache.clear()
        self.enterContext(patch.object(setup, "cache", self.cache))
        self.factory = APIRequestFactory()
        self.url = reverse("luma_event_setup")
        self.view = LumaEventSetupView.as_view()
        self.seq = 0
        self.roles = self.enterContext(patch(
            "integrations.api_views_event_setup.active_slack_roster_role", return_value="committee"
        ))
        self.enterContext(patch.object(setup.timezone, "now", return_value=NOW))
        self.art = self.enterContext(patch.object(setup, "prepare_art", return_value=(COVER, GIF)))
        self.network = self.enterContext(patch(
            "integrations.services.luma_event_writer.requests.request", side_effect=self.remote
        ))
        self.created, self.updates, self.listings = [], [], []
        self.unknown_create = self.unknown_publish = self.unreadable = False

    def remote(self, method, url, **kwargs):
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"]["x-luma-api-key"], "australian-test")
        path = url.split("/v1/")[1]
        if path == "calendars/get":
            body = {"slug": "australian-ai", "id": CALENDAR_ID, "launch_status": "launched"}
        elif path == "calendars/events/list":
            body = {"entries": self.listings, "has_more": False}
        elif path == "events/create":
            self.assertEqual(method, "POST")
            self.created.append(deepcopy(kwargs["json"]))
            if self.unknown_create:
                raise requests.Timeout("SECRET")
            self.event = deepcopy(self.created[-1])
            self.tiers = self.event.pop("ticket_types")
            self.event.update(id="evt-test", calendar_id=CALENDAR_ID, access="manage", platform="luma",
                              url="https://luma.com/" + self.event.pop("slug"))
            self.event["description_md"] = self.event["description_md"].replace(
                "/test/", "/cdn-cgi/image/format=auto,anim=false,width=800/test/"
            )
            body = {"id": self.event["id"]}
        elif path == "events/update":
            self.updates.append(kwargs["json"])
            self.event.update(visibility="public", registration_open=True, require_approval=True)
            if self.unknown_publish:
                raise requests.Timeout("SECRET")
            body = {}
        else:
            self.assertEqual(kwargs["params"]["event_id"], "evt-test")
            if self.unreadable:
                raise requests.Timeout()
            self.assertIn(path, ["events/get", "events/ticket-types/list"])
            body = self.event if path == "events/get" else {"entries": self.tiers}
        response = Mock(status_code=200)
        response.json.return_value = deepcopy(body)
        return response

    def send(self, action="preview", value=BRIEF, *, status=200, key="isolated-test", **changes):
        self.seq += 1
        body = {"action": action, "slack_user_id": "UADMIN", "channel_id": "DROOM",
                "slack_team_id": "TMLAI", "event_id": f"EvTEST{self.seq}",
                "details" if action == "preview" else "token": value, **changes}
        req = self.factory.post(self.url, body, format="json", HTTP_X_API_KEY=key)
        response = self.view(req)
        self.assertEqual(response.status_code, status, response.data)
        return response.data.get("message", "")

    def command(self, message, action="create"):
        match = re.search(rf"\n{action} event ([a-f0-9]{{16}})$", message)
        self.assertTrue(match, message)
        return match.group(1)

    def test_preview_create_recheck_then_publish(self):
        preview = self.send()
        self.assertIn("Australian AI Events Calendar", preview)
        self.assertIn("A$24.60", preview)
        self.assertIn("AEDT", preview)
        self.assertFalse(self.created)
        self.art.assert_not_called()
        create = self.command(preview)
        result = self.send("create", create)
        self.assertIn("registration closed", result)
        publish = self.command(result, "publish")
        self.assertFalse(self.updates)
        event, = self.created
        self.assertEqual(event["visibility"], "private")
        self.assertFalse(event["registration_open"])
        self.assertEqual(event["max_capacity"], 210)
        self.assertFalse(event["can_register_for_multiple_tickets"])
        self.assertFalse(event["show_guest_list"])
        self.assertEqual(event["waitlist_status"], "disabled")
        self.assertEqual(event["location_visibility"], "guests-only")
        self.assertEqual(event["feedback_email"], {"enabled": True})
        self.assertTrue(event["confirmation_email_md"])
        self.assertTrue(event["pending_approval_email_md"])
        self.assertEqual(event["start_at"], "2030-01-14T07:15:00Z")
        self.assertEqual(event["cover_url"], COVER)
        self.assertTrue(event["description_md"].startswith("!["))
        self.assertIn(GIF, event["description_md"])
        self.assertNotIn(BRIEF["venue"], event["description_md"])
        self.assertIn("Member perks", event["description_md"])
        self.assertIn("Organiser approval", event["description_md"])
        self.assertEqual([(t["name"], t["cents"], t["max_capacity"]) for t in self.tiers],
                         [("Standard", 2460, 200), ("Early Bird", 1460, 10), ("Late Bird", 3460, 50)])
        self.assertTrue(all(t["require_approval"] and t["currency"] == "aud" for t in self.tiers))
        for t in self.tiers[:2]:
            self.assertEqual(t["valid_end_at"], "2030-01-12T07:15:00Z")
            self.assertEqual(t["valid_end_at"], self.tiers[2]["valid_start_at"])
        age, diet, email = event["registration_questions"]
        self.assertTrue(age["required"] and diet["required"] and diet["multiple"])
        self.assertIn("None", diet["options"])
        self.assertFalse(email["required"])
        self.assertEqual(email["question_type"], "agree-check")
        self.assertEqual(email["label"], "Can MLAI email you about future event invitations and community news?")
        self.assertIn(self.event["url"], self.send("publish", publish))
        self.assertIn("Registration is open", self.send("publish", publish))
        self.assertIn("Registration is open", self.send("create", create))
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.updates, [dict(event_id="evt-test", visibility="public",
                                            registration_open=True, suppress_email=True)])

    def test_partial_brief_and_revision_supersede_old_token(self):
        first = self.send(value={"name": BRIEF["name"]})
        self.assertIn("capacity", first)
        self.assertIn("finish time", first)
        self.network.assert_not_called()
        changes = dict(BRIEF, continue_draft=True)
        changes.pop("name")
        old = self.command(self.send(value=changes))
        fresh = self.command(self.send(value={"continue_draft": True, "capacity": 32, "free": True}))
        self.send("create", old, status=409)
        self.send("create", fresh)
        self.assertEqual(self.tiers[0]["type"], "free")
        self.assertEqual(self.tiers[0]["max_capacity"], 32)
        self.assertNotIn("Roo Points", self.event["description_md"])
        self.assertEqual(len(self.tiers), 1)

    def test_isolated_auth_and_actor_required_before_access(self):
        for key in ("", "legacy-test", "internal-test"):
            self.send(status=403, key=key)
        for change in ({"slack_team_id": "TOTHER"}, {"channel_id": "CROOM"},
                       {"channel_id": "private-chat"}, {"event_id": "fake"}):
            self.send(status=403, **change)
        self.roles.assert_not_called()
        for role in (None, "partner", "portfolio_lead"):
            self.roles.return_value = role
            self.send(status=403)
        self.network.assert_not_called()

    def test_revoke_or_switch_actor_and_expiration(self):
        self.roles.return_value = "admin"
        create = self.command(self.send())
        self.send("create", create, status=409, slack_user_id="UOTHER")
        self.send("create", create, status=409, channel_id="DOTHER")
        self.send("publish", create, status=409)
        self.send("create", create, status=400, details=BRIEF)
        self.send("create", create, status=409, event_id="EvTEST1")
        self.roles.return_value = "partner"
        self.send("create", create, status=403)
        self.roles.return_value = "admin"
        self.cache.clear()
        self.send("create", create, status=409)
        self.assertFalse(self.created)
        publish = self.command(self.send("create", self.command(self.send())), "publish")
        self.roles.return_value = None
        self.send("publish", publish, status=403)
        self.assertFalse(self.updates)

    def test_authenticated_private_chat_handoff(self):
        self.send(channel_id="private-chat", event_id="mlai-chat:" + "a" * 64)
        self.send(channel_id="private-chat", event_id="mlai-chat:" + "a" * 64, status=409)

    def test_changed_tickets_refuse_publication(self):
        token = self.command(self.send("create", self.command(self.send())), "publish")
        self.tiers[0]["require_approval"] = False
        self.assertIn("ticket_types", self.send("publish", token, status=409))
        self.assertFalse(self.updates)

    def test_timeout_after_write_recovers_without_reissuing(self):
        create = self.command(self.send())
        self.unreadable = True
        self.assertIn("evt-test", self.send("create", create, status=409))
        self.unreadable = False
        publish = self.command(self.send("create", create), "publish")
        self.unknown_publish = True
        self.assertIn("Registration is open", self.send("publish", publish))
        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(self.updates), 1)

    def test_unknown_create_and_cross_organiser_duplicate_prevention(self):
        first = self.command(self.send())
        second = self.command(self.send(slack_user_id="UOTHER"))
        self.unknown_create = True
        self.assertNotIn("SECRET", self.send("create", first, status=409))
        self.send("create", first, status=409)
        self.send("create", second, status=409, slack_user_id="UOTHER")
        self.assertEqual(len(self.created), 1)

    def test_duplicate_arrives_between_preview_and_confirmation(self):
        token = self.command(self.send())
        self.listings.append({"name": BRIEF["name"], "start_at": "2030-01-14T07:15:00Z"})
        self.send("create", token, status=409)
        self.art.assert_not_called()
        self.assertFalse(self.created)

    def test_invalid_or_unsafe_values(self):
        for invalid in ({"capacity": True}, {"standard_cents": 5.5}, {"free": "true"},
                        {"free": True, "late_count": 10}, {"timezone": "America/New_York"},
                        {"cover_url": "https://elsewhere.invalid/cover.jpg"},
                        {"summary": "<!channel>"}, {"speaker": "![fake](url)"},
                        {"start_at": "2030-01-14"}, {"end_at": "2030-01-14T16:00"},
                        {"registration_open": True}, {"calendar_id": "cal-wrong"},
                        {"cutoff": "2020-01-01T09:00"}, {"early_count": 211}):
            with self.subTest(fields=invalid):
                self.send(value={**BRIEF, **invalid}, status=400)
        self.network.assert_not_called()

    def test_dst_gap_fold_and_real_elapsed_cutoff(self):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("Australia/Melbourne")
        for when in ("2030-10-06T02:30", "2030-04-07T02:30", "2030-01-14T18:15+10:00"):
            with self.assertRaises(playbook.BriefError):
                playbook.local_time(when, zone)
        start = playbook.local_time("2030-04-07T02:30+10:00", zone)
        _, cutoff = playbook.ticket_plan(BRIEF, start, NOW)
        self.assertEqual(cutoff.hour, 3)
        self.assertEqual(cutoff.tzname(), "AEDT")

    def test_online_single_price_and_no_unverified_perks(self):
        brief = dict(BRIEF, meeting_url="https://example.org/meeting", start_at="2030-01-02T11:00",
                     end_at="2030-01-02T12:00", standard_cents=1100)
        brief.pop("venue")
        with self.settings(ROO_EVENT_PERKS_AUTO="off"):
            self.send("create", self.command(self.send(value=brief)))
        self.assertEqual(len(self.tiers), 1)
        self.assertEqual(self.tiers[0]["cents"], 1100)
        self.assertNotIn("Roo Points", self.event["description_md"])
        self.assertNotIn("meeting", self.event["description_md"])
        self.assertNotIn("geo_address_json", self.event)
        self.assertEqual(self.event["meeting_url"], brief["meeting_url"])

    def test_dont_publish_after_cutoff_or_perk_change(self):
        publish = self.command(self.send("create", self.command(self.send())), "publish")
        with self.settings(ROO_EVENT_PERKS_AUTO="off"):
            self.assertIn("perks changed", self.send("publish", publish, status=409))
        setup.timezone.now.return_value = datetime(2030, 1, 12, 7, 15, tzinfo=timezone.utc)
        self.assertIn("window has closed", self.send("publish", publish, status=409))
        self.assertFalse(self.updates)

    def test_venue_and_joining_link_must_stay_private(self):
        for k in ("name", "speaker", "summary", "agenda"):
            self.send(value=dict(BRIEF, **{k: "Come to 123 Example Street!"}), status=400)
        data = dict(BRIEF, meeting_url="https://meet.example.org/private", summary="Go to meet.example.org/private")
        data.pop("venue")
        self.send(value=data, status=400)
        self.network.assert_not_called()

    def test_prices_and_clock_survive_customisation(self):
        brief = dict(BRIEF, capacity=50, standard_cents=3000, early_count=5, late_count=8,
                     early_cents=2000, late_cents=4000, timezone="Australia/Perth", cutoff="2030-01-13T18:15")
        token = self.command(self.send(value=brief))
        self.send("create", token)
        self.assertEqual(self.event["start_at"], "2030-01-14T10:15:00Z")
        self.assertEqual(self.tiers[2]["valid_start_at"], "2030-01-13T10:15:00Z")
        self.assertEqual([t["max_capacity"] for t in self.tiers], [45, 5, 8])

    def test_feature_off_or_aliased_credentials(self):
        with self.settings(ROO_LUMA_EVENT_SETUP_ENABLED=False):
            self.send(status=503)
        with self.settings(INTERNAL_API_KEY="isolated-test"):
            self.send(status=403)
        self.roles.assert_not_called()
        self.network.assert_not_called()
