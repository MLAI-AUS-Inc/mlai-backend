"""Member badge endpoints (B11, 02 §10.1): unseen, acknowledge, visibility and Still to earn.

DB-backed (SQLite lane). Own rows only; the catch-up notice is one count.
All names and addresses are synthetic.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.test_badge_readers import COMMUNITY, grant, receipt, tier
from community_chat.volunteer.badges.catalogue import badge_catalogue, definition, tiers
from community_chat.volunteer.models import VolunteerMemberState, VolunteerSourceReceipt

BASE = "/api/v1/community-chat/volunteer/badges/"
FLAGS = dict(
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED=True,
    FOUNDER_TEST_ORGANIZATION_IDS="",
    APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=[],
)


def live(user, badge, source="auto", **metadata):
    return grant(user, badge, source=source, awarded_on="2026-11-20", **metadata)


@override_settings(**FLAGS)
class MemberBadgeApiTests(TestCase):
    def setUp(self):
        # The member endpoints share the community_chat_home throttle bucket,
        # keyed by user id, and SQLite reuses ids between tests.
        cache.clear()
        self.addCleanup(cache.clear)
        users = get_user_model().objects
        self.member = users.create_user(email="badge-member@example.test", first_name="Sam")
        self.other = users.create_user(email="badge-other@example.test", first_name="Alex")
        self.client = APIClient()
        self.client.force_authenticate(self.member)

    def get(self, path):
        return self.client.get(BASE + path)

    def metadata(self, row):
        row.refresh_from_db()
        return row.metadata

    def test_off_is_not_found_everywhere(self):
        with override_settings(COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED=False):
            self.assertEqual(self.get("unseen/").status_code, 404)
            self.assertEqual(self.get("next/").status_code, 404)
            self.assertEqual(self.client.post(BASE + "acknowledge/", {"keys": []}, format="json").status_code, 404)
            response = self.client.patch(BASE + "hello.intro/visibility/", {"visibility": "hidden"}, format="json")
        self.assertEqual((response.status_code, response.data["error"]), (404, "badges_disabled"))

    def test_signed_out_is_refused(self):
        self.assertIn(APIClient().get(BASE + "unseen/").status_code, (401, 403))

    def test_unseen_lists_own_live_rows_and_one_catch_up_count(self):
        auto = live(self.member, "hello.intro")
        approval = live(self.member, "event.crew", source="approval")
        tier_row = tier(self.member, "event.regular", 5, source="auto", public_reason="Regular: 5 reached.")
        live(self.member, "hello.attend", source="backfill")
        live(self.member, "build.bug", source="backfill")
        grant(self.member, "design.ux")                                     # reviewed import: never a notice
        live(self.member, "hello.deliver", seen_at="2026-11-21T00:00:00+00:00")
        live(self.other, "hello.steady")
        response = self.get("unseen/")
        self.assertEqual(response.status_code, 200)
        keys = [badge["key"] for badge in response.data["badges"]]
        self.assertEqual(sorted(keys), sorted([auto.source_key, approval.source_key, tier_row.source_key]))
        self.assertEqual(response.data["catch_up"], {"count": 2})
        row = next(badge for badge in response.data["badges"] if badge["key"] == tier_row.source_key)
        self.assertEqual((row["id"], row["tier"], row["unit"]), ("event.regular", 5, ["event", "events"]))
        self.assertNotIn("@", str(response.data))

    def test_unseen_caps_at_ten(self):
        for badge in ("hello.intro", "hello.attend", "hello.deliver", "hello.steady", "event.crew", "build.bug",
                      "build.report", "build.qa", "content.recap", "content.article", "hello.induct"):
            live(self.member, badge)
        self.assertEqual(len(self.get("unseen/").data["badges"]), 10)

    def test_acknowledge_marks_own_rows_and_catch_up_once(self):
        mine = live(self.member, "hello.intro")
        theirs = live(self.other, "hello.intro")
        backfilled = live(self.member, "hello.attend", source="backfill")
        response = self.client.post(BASE + "acknowledge/", {"keys": [mine.source_key, theirs.source_key]},
                                    format="json")
        self.assertEqual(response.data, {"acknowledged": 1})
        self.assertIn("seen_at", self.metadata(mine))
        self.assertNotIn("seen_at", self.metadata(theirs))
        self.assertEqual(self.get("unseen/").data, {"badges": [], "catch_up": {"count": 1}})
        self.client.post(BASE + "acknowledge/", {"keys": [], "catch_up": True}, format="json")
        self.assertIn("seen_at", self.metadata(backfilled))
        self.assertEqual(self.get("unseen/").data, {"badges": [], "catch_up": None})
        again = self.client.post(BASE + "acknowledge/", {"keys": [mine.source_key], "catch_up": True}, format="json")
        self.assertEqual(again.data, {"acknowledged": 0})

    def test_acknowledge_refuses_bad_bodies(self):
        self.assertEqual(self.client.post(BASE + "acknowledge/", {"keys": "x"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(BASE + "acknowledge/", {"keys": ["k"] * 51}, format="json").status_code, 400)
        self.assertEqual(self.client.post(BASE + "acknowledge/", {"catch_up": "yes"}, format="json").status_code, 400)

    def test_visibility_on_own_grant_only(self):
        mine = live(self.member, "hello.intro")
        theirs = live(self.other, "event.crew")
        response = self.client.patch(BASE + "hello.intro/visibility/", {"visibility": "hidden"}, format="json")
        self.assertEqual(response.data, {"id": "hello.intro", "visibility": "hidden", "hidden": True})
        self.assertEqual(self.metadata(mine)["member_visibility"], "hidden")
        response = self.client.patch(BASE + "hello.intro/visibility/", {"visibility": "default"}, format="json")
        self.assertFalse(response.data["hidden"])
        response = self.client.patch(BASE + "event.crew/visibility/", {"visibility": "hidden"}, format="json")
        self.assertEqual((response.status_code, response.data["error"]), (404, "not_found"))
        self.assertNotIn("member_visibility", self.metadata(theirs))
        response = self.client.patch(BASE + "hello.intro/visibility/", {"visibility": "public"}, format="json")
        self.assertEqual((response.status_code, response.data["error"]), (400, "invalid_visibility"))

    def test_a_revoked_grant_cannot_be_shown(self):
        receipt(self.member, f"volunteer-badge:{self.member.pk}:hello.intro", "badge_grant", status="revoked",
                badge_id="hello.intro", public_reason="Introduced themselves.")
        response = self.client.patch(BASE + "hello.intro/visibility/", {"visibility": "shown"}, format="json")
        self.assertEqual(response.status_code, 404)

    def test_next_lists_everyone_badges_and_skips_held_ones(self):
        live(self.member, "hello.intro")
        response = self.get("next/")
        self.assertEqual(response.status_code, 200)
        ids = [badge["id"] for badge in response.data["badges"]]
        self.assertLessEqual(len(ids), 6)
        self.assertNotIn("hello.intro", ids)
        for badge_id in ids:
            self.assertEqual((definition(badge_id)["mode"], definition(badge_id)["audience"]), ("auto", "everyone"))

    def test_next_shows_founder_mentor_and_volunteer_badges_only_to_them(self):
        from community_chat.volunteer.badges import member

        def audiences():
            return {definition(badge["id"])["audience"] for badge in member.next_badges(self.member)["badges"]}

        for badge_id, entry in badge_catalogue().items():
            if entry["mode"] == "auto" and entry["audience"] == "everyone":
                live(self.member, badge_id)
                if entry["tiers"]:
                    tier(self.member, badge_id, entry["tiers"][-1], source="auto")
        self.assertEqual(audiences(), set())
        self.assertEqual(member._audiences(self.member), {"everyone"})
        f.company_for(self.member)
        self.assertEqual(audiences(), {"founder"})
        f.mentor(self.member)
        VolunteerMemberState.objects.create(community=COMMUNITY, user=self.member)
        self.assertEqual(member._audiences(self.member), {"everyone", "founder", "mentor", "volunteer"})

    def test_next_gives_the_next_tier_with_progress_first(self):
        live(self.member, "event.regular")
        tier(self.member, "event.regular", 1, source="auto")
        from unittest.mock import patch

        from community_chat.volunteer.badges.rules import REGISTRY

        with patch.object(type(REGISTRY["events.checked_in"]), "recount", return_value={self.member.pk: 3}):
            first = self.get("next/").data["badges"][0]
        target = next(value for value in tiers("event.regular") if value > 1)
        self.assertEqual((first["id"], first["tier"], first["progress"]), ("event.regular", target,
                                                                           {"current": 3, "target": target}))

    def test_staff_get_no_automatic_badges_to_earn(self):
        staff = get_user_model().objects.create_user(email="badge-staff@example.test", is_staff=True)
        self.client.force_authenticate(staff)
        self.assertEqual(self.get("next/").data, {"badges": []})

    def test_writes_never_touch_identity_or_status(self):
        mine = live(self.member, "hello.intro")
        before = VolunteerSourceReceipt.objects.filter(pk=mine.pk).values("status", "source_key", "kind").get()
        self.client.post(BASE + "acknowledge/", {"keys": [mine.source_key]}, format="json")
        self.client.patch(BASE + "hello.intro/visibility/", {"visibility": "hidden"}, format="json")
        after = VolunteerSourceReceipt.objects.filter(pk=mine.pk).values("status", "source_key", "kind").get()
        self.assertEqual(before, after)
