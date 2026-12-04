"""Level and badge gates and the "what's unlocked" endpoint; needs the database."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.volunteer import gate_policy, gates, ladder
from community_chat.volunteer.gate_policy import Gate, Requirement
from community_chat.volunteer.models import VolunteerMemberState, VolunteerSourceReceipt
from community_chat.volunteer.policy import MICROROO

SCOPE = "volunteer-gate-tests"
URL = "/api/v1/community-chat/volunteer/unlocks/"
LEVEL_3 = ladder.threshold(3) * MICROROO
LISTED = tuple(
    Gate(row.id, row.title, row.unlocks, row.options, kind=row.kind, listed=True)
    for row in gate_policy.CATALOGUE
)


def promo():
    return gate_policy.BY_ID["chat.promo_post"]


@override_settings(
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=SCOPE,
)
class GateTests(TestCase):
    def member(self, name, opening=0, *, state=True):
        user = get_user_model().objects.create_user(email=f"gate-{name}@example.test")
        if state:
            VolunteerMemberState.objects.create(community=SCOPE, user=user, historical_microroo=opening)
        return user

    def grant(self, user, badge, *, status="awarded", community=SCOPE, key=None, kind="badge_grant"):
        return VolunteerSourceReceipt.objects.create(
            community=community, actor=user, origin="volunteer_badges", kind=kind,
            source_key=key or f"volunteer-badge:{user.pk}:{badge}", status=status,
            occurred_at=timezone.now(), metadata={"badge_id": badge, "public_reason": ""},
        )

    def test_no_state_row_is_unconfirmed_and_creates_nothing(self):
        user = self.member("new", state=False)
        before = VolunteerMemberState.objects.count()
        self.assertIsNone(gates.member_level(user))
        result = gates.check(user, "merch.tee")
        self.assertEqual(result["status"], gates.UNCONFIRMED)
        self.assertIsNone(result["eligible"])
        self.assertTrue(gates.allows(result))
        self.assertEqual(VolunteerMemberState.objects.count(), before)

    def test_history_being_checked_is_unconfirmed_and_allowed(self):
        user = self.member("pending", None)
        result = gates.check(user, "merch.tee")
        self.assertEqual(result["status"], gates.UNCONFIRMED)
        self.assertEqual(result["missing"], [[{
            "type": "level", "level": 3, "current_level": None, "points_needed": None,
        }]])
        self.assertTrue(gates.allows(result))
        self.assertEqual(gates.require(user, "merch.tee")["status"], gates.UNCONFIRMED)

    def test_threshold_is_eligible_and_one_point_short_is_locked(self):
        reached = self.member("reached", LEVEL_3)
        short = self.member("short", LEVEL_3 - MICROROO)
        self.assertEqual(gates.member_level(reached), 3)
        self.assertEqual(
            gates.check(reached, "merch.tee"),
            {"id": "merch.tee", "kind": "perk", "status": "eligible", "eligible": True, "missing": []},
        )
        locked = gates.check(short, "merch.tee")
        self.assertEqual(locked["status"], gates.LOCKED)
        self.assertFalse(locked["eligible"])
        self.assertFalse(gates.allows(locked))
        self.assertEqual(locked["missing"], [[{
            "type": "level", "level": 3, "current_level": 2, "points_needed": "1",
        }]])

    def test_awarded_badge_counts_without_a_published_profile(self):
        user = self.member("badge")
        self.grant(user, "hello.deliver")
        self.assertTrue(gates.has_badge(user, "hello.deliver"))
        self.assertEqual(gates.badges_for(user), frozenset({"hello.deliver"}))

    def test_only_awarded_grants_under_the_grant_key_count(self):
        user = self.member("other-states")
        other = self.member("someone-else")
        self.grant(user, "hello.intro", status="revoked")
        self.grant(user, "hello.attend", status="pending")
        self.grant(user, "hello.induct", status="proposed")
        self.grant(user, "hello.deliver", community="another-community")
        self.grant(user, "not.a.badge")
        self.grant(user, "hello.deliver", key=f"volunteer-badge-proposal:{user.pk}:hello.deliver")
        self.grant(user, "hello.deliver", key=f"volunteer-badge-tier:{user.pk}:hello.deliver:2")
        self.grant(user, "hello.deliver", key=f"volunteer-badge:{other.pk}:hello.deliver")
        self.grant(user, "hello.deliver", key=f"volunteer-badge:{user.pk}:event.lead")
        self.grant(user, "hello.deliver", kind="profile_publication")
        self.assertEqual(gates.badges_for(user), frozenset())
        self.assertFalse(gates.has_badge(user, "hello.deliver"))

    def test_promo_passes_with_the_badge_alone_and_lists_both_options_when_locked(self):
        badge_only = self.member("badge-only")
        self.grant(badge_only, "hello.deliver")
        self.assertEqual(gates.check(badge_only, promo())["status"], gates.ELIGIBLE)

        locked = gates.check(self.member("nothing"), promo())
        self.assertEqual(locked["status"], gates.LOCKED)
        self.assertEqual(locked["missing"], [
            [{"type": "level", "level": 3, "current_level": 0, "points_needed": str(ladder.threshold(3))}],
            [{"type": "badge", "badge_id": "hello.deliver", "name": "Did the Thing"}],
        ])

    def test_unknown_level_without_the_badge_is_unconfirmed_not_locked(self):
        result = gates.check(self.member("pending-promo", None), promo())
        self.assertEqual(result["status"], gates.UNCONFIRMED)
        self.assertEqual(len(result["missing"]), 2)

    def test_badge_and_level_option_needs_both(self):
        both = Gate("test.both", "Both", "Both.", (Requirement(min_level=3, badges=("hello.deliver",)),))
        user = self.member("both", LEVEL_3)
        self.assertEqual(gates.check(user, both)["missing"], [[
            {"type": "badge", "badge_id": "hello.deliver", "name": "Did the Thing"},
        ]])
        self.grant(user, "hello.deliver")
        self.assertEqual(gates.check(user, both)["status"], gates.ELIGIBLE)

    def test_require_raises_only_when_locked_and_never_for_readiness(self):
        user = self.member("require", LEVEL_3 - MICROROO)
        with self.assertRaises(gates.GateError) as caught:
            gates.require(user, "merch.tee")
        self.assertEqual((caught.exception.code, caught.exception.status), ("gate_locked", 403))
        self.assertEqual(caught.exception.gate_id, "merch.tee")
        self.assertEqual(caught.exception.missing[0][0]["level"], 3)
        self.assertEqual(gates.check(user, "committee.readiness")["status"], gates.LOCKED)
        self.assertEqual(gates.require(user, "committee.readiness")["status"], gates.LOCKED)
        self.assertEqual(gates.require(self.member("ok", LEVEL_3), "merch.tee")["status"], gates.ELIGIBLE)

    def test_unknown_gate_id_is_a_programming_error(self):
        with self.assertRaises(KeyError):
            gates.check(self.member("typo"), "no.such.gate")

    def test_relay_progress_is_empty_and_free_while_its_flag_is_off(self):
        user = self.member("relay-off", LEVEL_3)
        self.grant(user, "hello.deliver")
        with self.assertNumQueries(0):
            self.assertEqual(gates.relay_progress(user), {"level": None, "badges": []})
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_RELAY_PROGRESS_ENABLED=True):
            self.assertEqual(gates.relay_progress(None), {"level": None, "badges": []})
            self.assertEqual(gates.relay_progress(user), {"level": 3, "badges": ["hello.deliver"]})

    def test_volunteer_disabled_means_unknown_level(self):
        user = self.member("disabled", LEVEL_3)
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_ENABLED=False):
            self.assertIsNone(gates.member_level(user))

    def test_standing_uses_a_bounded_number_of_read_queries(self):
        user = self.member("queries", LEVEL_3)
        self.grant(user, "hello.deliver")
        with CaptureQueriesContext(connection) as queries:
            current = gates.standing(user)
        self.assertEqual(current, gates.Standing(LEVEL_3, 3, frozenset({"hello.deliver"})))
        # State, opening entries, approved records, corrections, later credits, badges.
        self.assertLessEqual(len(queries), 6)
        for query in queries.captured_queries:
            self.assertTrue(query["sql"].lstrip().upper().startswith("SELECT"), query["sql"])
            self.assertNotIn("FOR UPDATE", query["sql"].upper())


@override_settings(
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=SCOPE,
    COMMUNITY_CHAT_VOLUNTEER_GATES_ENABLED=True,
)
class UnlocksViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="unlocks@example.test")
        self.other = get_user_model().objects.create_user(email="unlocks-other@example.test")
        VolunteerMemberState.objects.create(community=SCOPE, user=self.user, historical_microroo=LEVEL_3)
        VolunteerMemberState.objects.create(community=SCOPE, user=self.other, historical_microroo=None)
        VolunteerSourceReceipt.objects.create(
            community=SCOPE, actor=self.other, origin="volunteer_badges", kind="badge_grant",
            source_key=f"volunteer-badge:{self.other.pk}:hello.deliver", status="awarded",
            occurred_at=timezone.now(), metadata={"badge_id": "hello.deliver"},
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_flag_off_is_not_found(self):
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_GATES_ENABLED=False):
            response = self.client.get(URL)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data["error"], "gates_disabled")

    def test_unlisted_rows_are_hidden_until_preview(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response.data, {
            "policy": gate_policy.VERSION, "ladder": ladder.VERSION, "level": 3,
            "history_reconciled": True, "gates": [],
        })
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_GATES_PREVIEW_ENABLED=True):
            response = self.client.get(URL)
        rows = {row["id"]: row for row in response.data["gates"]}
        self.assertEqual(list(rows), [row.id for row in gate_policy.CATALOGUE])
        self.assertEqual(rows["merch.tee"]["status"], "eligible")
        self.assertEqual(rows["merch.tee"]["title"], "MLAI tee")
        self.assertEqual(rows["merch.tee"]["unlocks"], "Redeem the MLAI tee.")
        self.assertEqual(rows["coworking.price_6"]["status"], "locked")
        self.assertEqual(rows["coworking.price_6"]["missing"][0][0]["points_needed"], str(ladder.threshold(4) - ladder.threshold(3)))
        self.assertEqual(rows["committee.readiness"]["kind"], "readiness")

    def test_listed_rows_are_shown_without_preview(self):
        with patch.object(gate_policy, "CATALOGUE", LISTED):
            response = self.client.get(URL)
        self.assertEqual(len(response.data["gates"]), len(LISTED))

    def test_unauthenticated_request_is_refused(self):
        response = APIClient().get(URL)
        self.assertIn(response.status_code, (401, 403))

    def test_unknown_history_is_unreconciled_and_unconfirmed(self):
        self.client.force_authenticate(self.other)
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_GATES_PREVIEW_ENABLED=True):
            response = self.client.get(URL)
        self.assertIsNone(response.data["level"])
        self.assertFalse(response.data["history_reconciled"])
        rows = {row["id"]: row for row in response.data["gates"]}
        self.assertEqual(rows["merch.tee"]["status"], "unconfirmed")
        self.assertIsNone(rows["merch.tee"]["eligible"])
        self.assertEqual(rows["chat.promo_post"]["status"], "eligible")

    def test_response_holds_only_the_callers_own_data(self):
        newcomer = get_user_model().objects.create_user(email="unlocks-new@example.test")
        VolunteerMemberState.objects.create(community=SCOPE, user=newcomer, historical_microroo=0)
        self.client.force_authenticate(newcomer)
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_GATES_PREVIEW_ENABLED=True):
            response = self.client.get(URL)
        rows = {row["id"]: row for row in response.data["gates"]}
        # Another member's badge and level never unlock anything for the caller.
        self.assertEqual(response.data["level"], 0)
        self.assertEqual(rows["chat.promo_post"]["status"], "locked")
        self.assertEqual(rows["merch.tee"]["status"], "locked")
        body = response.content.decode()
        self.assertNotIn(str(self.other.pk) + ":", body)
        self.assertNotIn(self.other.email, body)
        self.assertEqual(
            set(response.data), {"policy", "ladder", "level", "history_reconciled", "gates"}
        )
