"""Badge reveal: face-down cards, the flip, its one-time Roo and who sees what.

DB-backed (SQLite lane). All names and addresses are synthetic.
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.tests.test_badge_readers import COMMUNITY, grant, tier
from community_chat.volunteer import credits
from community_chat.volunteer.badges import reveal
from community_chat.volunteer.badges.catalogue import REVEAL_BANDS, badge_catalogue, reveal_roo
from community_chat.volunteer.profile_progression import profile_progressions
from roo.models import Ledger

BASE = "/api/v1/community-chat/volunteer/badges/"
START = "2026-12-01T00:00:00+00:00"
FLAGS = dict(
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=True,
    COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED=True,
    COMMUNITY_CHAT_BADGE_REVEAL_ENABLED=True,
    COMMUNITY_CHAT_BADGE_REVEAL_POINTS_ENABLED=True,
    COMMUNITY_CHAT_BADGE_REVEAL_FROM=START,
    FOUNDER_TEST_ORGANIZATION_IDS="",
    APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=[],
)


def live(user, badge, source="auto", **metadata):
    return grant(user, badge, source=source, awarded_on="2026-12-02", **metadata)


def backdate(row, when="2026-11-01T00:00:00+00:00"):
    type(row).objects.filter(pk=row.pk).update(created_at=when)
    row.refresh_from_db()
    return row


class RevealBandTests(SimpleTestCase):
    def test_every_badge_has_a_band(self):
        for badge_id, entry in badge_catalogue().items():
            self.assertIn(entry["reveal_band"], REVEAL_BANDS, badge_id)

    def test_tiers_step_up_one_band_capped_at_gold_for_automatic_badges(self):
        # event.regular is an automatic bronze badge with four tiers.
        self.assertEqual([reveal_roo("event.regular", level) for level in (1, 2, 3, 4)], [5, 15, 40, 40])
        self.assertEqual(reveal_roo("hello.intro"), 5)
        self.assertEqual(reveal_roo("no.such.badge"), 0)

    def test_reveal_credit_never_counts_toward_level(self):
        self.assertEqual(credits.REFERENCE_LABELS["BADGE_REVEAL"][0], credits.NOT_LEVEL)

    def test_switch_needs_a_valid_aware_start(self):
        with override_settings(**{**FLAGS, "COMMUNITY_CHAT_BADGE_REVEAL_FROM": ""}):
            self.assertFalse(reveal.enabled())
        with override_settings(**{**FLAGS, "COMMUNITY_CHAT_BADGE_REVEAL_FROM": "2026-12-01T00:00:00"}):
            self.assertFalse(reveal.enabled())
        with override_settings(**FLAGS):
            self.assertTrue(reveal.enabled())
        with override_settings(**{**FLAGS, "COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED": False}):
            self.assertFalse(reveal.enabled())


@override_settings(**FLAGS)
class BadgeRevealTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        users = get_user_model().objects
        self.member = users.create_user(email="reveal-member@example.test", first_name="Sam")
        self.other = users.create_user(email="reveal-other@example.test", first_name="Alex")
        self.admin = users.create_user(email="reveal-admin@example.test", is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(self.member)

    def board(self):
        return self.client.get(BASE + "board/")

    def flip(self, **body):
        return self.client.post(BASE + "reveal/", body, format="json")

    def ledger(self):
        return Ledger.objects.filter(user=self.member, reference_type="BADGE_REVEAL")

    def own_badge_ids(self, viewer):
        result = profile_progressions({self.member.pk: self.member}, viewer=viewer).get(self.member.pk, {})
        return sorted(badge["id"] for badge in result.get("badges", []))

    def test_off_is_not_found(self):
        with override_settings(COMMUNITY_CHAT_BADGE_REVEAL_ENABLED=False):
            self.assertEqual(self.board().status_code, 404)
            response = self.flip(all=True)
            self.assertEqual((response.status_code, response.data["error"]), (404, "badge_reveal_disabled"))
            self.assertNotIn("face_down", self.client.get(BASE + "unseen/").data)

    def test_only_new_live_grants_are_face_down(self):
        new = live(self.member, "hello.intro")
        live(self.member, "event.crew", source="approval")
        backdate(live(self.member, "hello.attend"))                     # before the switch-on: face up
        live(self.member, "build.bug", source="backfill")                # history: face up
        grant(self.member, "design.ux")                                  # reviewed import: face up
        live(self.other, "hello.intro")
        data = self.board().data
        self.assertEqual(data["counts"]["face_down"], 2)
        card = next(card for card in data["face_down"] if card["key"] == str(new.pk))
        self.assertEqual(card, {"key": str(new.pk), "track": "Getting started", "tier": None})
        self.assertNotIn("hello.intro", str(data["face_down"]))
        unseen = self.client.get(BASE + "unseen/").data
        self.assertEqual((unseen["face_down"], unseen["face_down_new"]), (2, 2))
        named = {badge["id"] for badge in unseen["badges"]}
        self.assertEqual(named, {"hello.attend"})                     # face-down ones are never named
        response = self.client.post(BASE + "acknowledge/", {"face_down": True}, format="json")
        self.assertEqual(response.data, {"acknowledged": 2})
        unseen = self.client.get(BASE + "unseen/").data
        self.assertEqual((unseen["face_down"], unseen["face_down_new"]), (2, 0))

    def test_flip_pays_the_band_once_and_marks_the_row(self):
        row = live(self.member, "hello.intro")
        response = self.flip(keys=[str(row.pk)])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["roo"], 5)
        flipped = response.data["revealed"][0]
        self.assertEqual((flipped["id"], flipped["name"], flipped["roo"]),
                         ("hello.intro", "Hello World With Legs", 5))
        row.refresh_from_db()
        self.assertTrue(row.metadata["revealed_at"])
        self.assertEqual(row.metadata["reveal_roo"], 5)
        self.assertIn("seen_at", row.metadata)
        self.assertEqual(self.ledger().count(), 1)
        self.assertEqual(self.ledger().get().delta, 5)
        again = self.flip(keys=[str(row.pk)])
        self.assertEqual((again.data["revealed"], again.data["roo"]), ([], 0))
        self.assertEqual(self.ledger().count(), 1)
        self.assertEqual(self.board().data["counts"]["face_down"], 0)

    def test_revoke_and_reaward_cannot_pay_twice(self):
        row = live(self.member, "hello.intro")
        self.flip(all=True)
        metadata = dict(row.metadata)                 # a re-award that lost the reveal keys
        type(row).objects.filter(pk=row.pk).update(metadata=metadata)
        self.flip(all=True)
        self.assertEqual(self.ledger().count(), 1)

    def test_other_peoples_keys_are_ignored(self):
        theirs = live(self.other, "hello.intro")
        response = self.flip(keys=[str(theirs.pk)])
        self.assertEqual(response.data["revealed"], [])
        theirs.refresh_from_db()
        self.assertNotIn("revealed_at", theirs.metadata)

    def test_points_switch_off_reveals_for_nothing(self):
        live(self.member, "hello.intro")
        with override_settings(COMMUNITY_CHAT_BADGE_REVEAL_POINTS_ENABLED=False):
            response = self.flip(all=True)
            self.assertFalse(self.board().data["points"])
        self.assertEqual((len(response.data["revealed"]), response.data["roo"]), (1, 0))
        self.assertFalse(self.ledger().exists())

    def test_revoked_before_reveal_is_no_card(self):
        live(self.member, "hello.intro", )
        type(live(self.member, "hello.attend")).objects.filter(
            source_key=f"volunteer-badge:{self.member.pk}:hello.attend").update(status="revoked")
        self.assertEqual(self.board().data["counts"]["face_down"], 1)

    def test_tiered_badge_flips_by_tier_with_the_base_alongside(self):
        base = live(self.member, "event.regular")
        first = tier(self.member, "event.regular", 5, source="auto", public_reason="Regular: 5 reached.")
        second = tier(self.member, "event.regular", 10, source="auto", public_reason="Regular: 10 reached.")
        data = self.board().data
        self.assertEqual(sorted(card["key"] for card in data["face_down"]),
                         sorted([str(first.pk), str(second.pk)]))
        response = self.flip(keys=[str(first.pk)])
        self.assertEqual(response.data["roo"], 5)
        base.refresh_from_db()
        self.assertEqual(base.metadata["reveal_roo"], 0)
        self.assertEqual(self.flip(keys=[str(second.pk)]).data["roo"], 15)

    def test_bad_bodies(self):
        self.assertEqual(self.flip(keys="x").status_code, 400)
        self.assertEqual(self.flip(keys=["k"] * 51).status_code, 400)
        self.assertEqual(self.flip(all="yes").status_code, 400)
        self.assertEqual(self.flip().status_code, 400)

    def test_face_down_badges_show_nowhere_until_flipped(self):
        live(self.member, "hello.intro")
        backdate(live(self.member, "hello.attend"))
        self.assertEqual(self.own_badge_ids(self.member), ["hello.attend"])
        self.assertEqual(self.own_badge_ids(self.other), ["hello.attend"])
        self.assertEqual(self.own_badge_ids(self.admin), ["hello.attend", "hello.intro"])
        self.flip(all=True)
        self.assertEqual(self.own_badge_ids(self.other), ["hello.attend", "hello.intro"])

    def test_to_earn_lists_unheld_badges_for_the_members_audiences(self):
        live(self.member, "hello.intro")
        with mock.patch("community_chat.volunteer.badges.member._progress", return_value=None):
            to_earn = self.board().data["to_earn"]
        ids = [badge["id"] for badge in to_earn]
        self.assertNotIn("hello.intro", ids)
        self.assertIn("event.regular", ids)
        self.assertNotIn("startup.add", ids)                           # founders only
        self.assertTrue(all(set(badge) >= {"criterion", "mode", "progress"} for badge in to_earn))

    def test_start_time_boundary(self):
        row = live(self.member, "hello.intro")
        backdate(row, (timezone.now() - timedelta(days=400)).isoformat())
        self.assertEqual(self.board().data["counts"]["face_down"], 0)
