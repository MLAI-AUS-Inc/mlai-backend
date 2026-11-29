"""Admin badge proposals and recent badges (02 §8.5 v1, §10.1), against the database."""

import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.test import TestCase, override_settings

from community_chat import admin_badges
from community_chat.tests.badge_rule_support import SETTINGS, make_user
from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import digest, keys
from community_chat.volunteer.badges.grants import grant_badge, revoke_badge
from community_chat.volunteer.badges.proposals import propose_badge
from community_chat.volunteer.models import BadgeDigestRun, VolunteerSourceReceipt
from roo.models import PointsAdmin

BADGE = "event.crew"
MORNING = datetime(2026, 11, 28, 20, 30, tzinfo=dt_timezone.utc)   # 07:30 on 29 Nov in Melbourne


@override_settings(**SETTINGS, COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True,
                   COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test")
class AdminBadgesTests(TestCase):
    def setUp(self):
        self.member = make_user("member")
        self.nominator = self.admin("nominator", "UNOMINATOR")
        self.approver = self.admin("approver", "UAPPROVER")

    def admin(self, name, slack_id, role="committee"):
        user = make_user(name, slack_id=slack_id)
        PointsAdmin.objects.create(slack_user_id=slack_id, user=user, role=role)
        return user

    def propose(self, member=None):
        result = propose_badge(member or self.member, BADGE, nominator=self.nominator, evidence_ref="nomination:1",
                               public_reason="Ran the door at the October build night.",
                               awarded_on=MORNING.date() - timedelta(days=1))
        self.assertEqual(result.status, "created")
        return VolunteerSourceReceipt.objects.get(source_key=result.key)

    def error(self, call, *args):
        with self.assertRaises(admin_badges.BadgeAdminError) as caught:
            call(*args)
        return caught.exception.code, caught.exception.status

    def test_list_shows_names_badges_and_links_never_emails(self):
        row = self.propose()
        with self.assertNumQueries(3):
            listing = admin_badges.list_proposals(self.approver)
        self.assertEqual(listing["total"], 1)
        proposal = listing["proposals"][0]
        self.assertEqual(proposal["id"], str(row.pk))
        self.assertEqual(proposal["member"]["profile_id"], str(self.member.community_chat_profile_id))
        self.assertEqual((proposal["badge"]["id"], proposal["nominator_role"]), (BADGE, "Committee"))
        self.assertEqual(proposal["evidence_url"],
                         f"https://chat.example.test/#/admin/member-progress?member={self.member.community_chat_profile_id}")
        self.assertTrue(proposal["can_decide"])
        self.assertNotIn("@", repr(listing))
        own = admin_badges.list_proposals(self.nominator)["proposals"][0]
        self.assertEqual((own["can_decide"], own["blocked_reason"]), (False, "nominator_cannot_approve"))
        self.assertEqual(self.error(admin_badges.list_proposals, self.approver, "awarded"), ("invalid_status", 400))

    def test_deep_link_pins_an_open_proposal_from_beyond_the_first_page(self):
        oldest, target = self.propose(), self.propose(make_user())
        with mock.patch.object(admin_badges, "LIST_LIMIT", 1):
            ordinary = admin_badges.list_proposals(self.approver)
            focused = admin_badges.list_proposals(self.approver, focus=str(target.pk))
        self.assertEqual([row["id"] for row in ordinary["proposals"]], [str(oldest.pk)])
        self.assertEqual([row["id"] for row in focused["proposals"]], [str(target.pk)])
        self.assertEqual(focused["total"], 2)

    def test_approve_and_skip_round_trip_with_mapped_refusals(self):
        row = self.propose()
        version = admin_badges.list_proposals(self.approver)["proposals"][0]["version"]
        self.assertEqual(self.error(admin_badges.decide, self.nominator, row.pk, "approve", version),
                         ("nominator_cannot_approve", 403))
        self.assertEqual(self.error(admin_badges.decide, self.approver, row.pk, "approve", "stale"),
                         ("version_conflict", 409))
        self.assertEqual(admin_badges.decide(self.approver, row.pk, "approve", version), {"outcome": "awarded"})
        self.assertTrue(VolunteerSourceReceipt.objects.filter(
            source_key=keys.grant_key(self.member.pk, BADGE), status=keys.AWARDED).exists())
        # The same decision again is harmless; the other one is already decided.
        self.assertEqual(admin_badges.decide(self.approver, row.pk, "approve", None), {"outcome": "awarded"})
        self.assertEqual(self.error(admin_badges.decide, self.approver, row.pk, "skip", None), ("already_decided", 409))
        other = make_user("other")
        skipped = self.propose(other)
        self.assertEqual(admin_badges.decide(self.approver, skipped.pk, "skip", None), {"outcome": "skipped"})
        self.assertEqual(self.error(admin_badges.decide, self.approver, uuid.uuid4(), "skip", None), ("not_found", 404))
        self.assertEqual(self.error(admin_badges.decide, self.approver, "nope", "skip", None), ("not_found", 404))
        self.assertEqual(self.error(admin_badges.decide, self.approver, row.pk, "maybe", None),
                         ("invalid_decision", 400))
        mine = self.propose(self.approver)
        self.assertEqual(self.error(admin_badges.decide, self.approver, mine.pk, "approve", None),
                         ("self_approval_forbidden", 403))
        lead = self.admin("lead", "ULEAD", role="portfolio_lead")
        self.assertEqual(self.error(admin_badges.decide, lead, skipped.pk, "approve", None), ("not_allowed", 403))

    def test_approving_a_manually_revoked_badge_is_refused_as_held_back(self):
        first = self.propose()
        self.assertEqual(admin_badges.decide(self.approver, first.pk, "approve", None), {"outcome": "awarded"})
        self.assertTrue(revoke_badge(self.member, BADGE, reason_code="committee_review", manual=True))
        row = self.propose()
        self.assertEqual(self.error(admin_badges.decide, self.approver, row.pk, "approve", None), ("held_back", 409))
        row.refresh_from_db()
        self.assertEqual(row.status, keys.PROPOSED)

    def test_recent_lists_one_reports_badges(self):
        grant_badge(self.member, BADGE, source="approval", awarded_on=MORNING.date() - timedelta(days=1),
                    evidence_ref="nomination:1", public_reason="Ran the door at the October build night.",
                    actor=self.approver)
        run = digest.build_digest(MORNING.date() + timedelta(days=1), now=datetime.now(dt_timezone.utc))
        recent = admin_badges.recent(run.local_date.isoformat(), BADGE)
        self.assertEqual((recent["date"], recent["badge"]["id"], recent["total"]),
                         (run.local_date.isoformat(), BADGE, 1))
        self.assertEqual(recent["grants"][0]["member"]["profile_id"], str(self.member.community_chat_profile_id))
        self.assertFalse(recent["grants"][0]["shadow"])
        self.assertEqual(admin_badges.recent(run.local_date.isoformat(), "hello.attend")["grants"], [])
        self.assertEqual(self.error(admin_badges.recent, "29-11-2026", None), ("invalid_date", 400))
        self.assertEqual(self.error(admin_badges.recent, None, "not.a_badge"), ("invalid_badge", 400))

    def test_recent_lists_would_have_awarded_names_in_shadow(self):
        payload = dict(mode="shadow", complete=True, local_date="2026-11-29",
                       window=dict(start="2026-11-27T13:00:00+00:00", end="2026-11-28T20:30:00+00:00"),
                       sections=dict(would_have_awarded=dict(total=1, groups=[
                           dict(badge_id="hello.attend", total=1, members=[dict(user_id=self.member.pk, tier=None)]),
                       ])))
        BadgeDigestRun.objects.create(community=community_id(), local_date=MORNING.date() + timedelta(days=1),
                                      mode="shadow", payload=payload, complete=True)
        recent = admin_badges.recent("2026-11-29", "hello.attend")
        self.assertEqual(recent["total"], 1)
        self.assertEqual((recent["grants"][0]["shadow"], recent["grants"][0]["member"]["name"]),
                         (True, self.member.first_name + " " + self.member.last_name))
