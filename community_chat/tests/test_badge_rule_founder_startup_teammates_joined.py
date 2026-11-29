"""Rule ``founder.startup_teammates_joined`` (``startup.team, tiers 1 and 3``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


def joiner(company, inviter, at, *, active=True, source="invite_link"):
    person = make_user("joiner")
    if active:
        f.device(person, at - timedelta(days=1))
    f.membership(company, person, at, source=source)
    return person, f.membership_event(company, inviter, person, at)


@override_settings(**SETTINGS)
class StartupTeammatesJoinedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.startup_teammates_joined"]
    expected_tier = 1
    query_budget = 10

    def create(self, user, at):
        _, event = joiner(f.shared_company(user), user, at)
        return f"founder_tools.startupmembershipevent:{event.pk}"

    def test_an_accepted_invitation_counts_and_the_same_joiner_counts_once(self):
        member = make_user()
        company = f.shared_company(member)
        person, _ = joiner(company, member, BASE)
        f.invitation(company, member, person, BASE + timedelta(minutes=1))
        other = make_user()
        f.device(other, BASE - timedelta(days=1))
        f.membership(company, other, BASE + timedelta(minutes=2))
        f.invitation(company, member, other, BASE + timedelta(minutes=2))
        self.assertEqual([hit.tier for hit in self.scan()[0]], [1])
        joiner(company, member, BASE + timedelta(minutes=3))
        self.assertEqual([hit.tier for hit in self.scan()[0]], [1, 3])

    def test_exclusions(self):
        from founder_tools.models import StartupMembership

        member = make_user()
        company = f.shared_company(member)
        joiner(company, member, BASE, active=False)                      # no activity of their own
        joiner(company, member, BASE, source="account_merge")
        f.membership_event(company, member, member, BASE)                # themselves
        removed, _ = joiner(company, member, BASE)
        StartupMembership.objects.filter(user=removed).update(removed_at=BASE + timedelta(days=2))
        self.assertEqual(self.scan()[0], [])

    def test_another_badge_counts_as_independent_activity(self):
        from community_chat.volunteer.badges.grants import grant_badge

        member = make_user()
        company = f.shared_company(member)
        person, _ = joiner(company, member, BASE, active=False)
        grant_badge(person, "hello.attend", source="auto", rule_id="events.first_checkin", rule_version=1, awarded_on=BASE.date(), evidence_ref="synthetic:1",
                    public_reason="Synthetic reason for a test grant.")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])

    def test_removal_within_seven_days_revokes(self):
        from founder_tools.models import StartupMembership

        member = make_user()
        company = f.shared_company(member)
        person, _ = joiner(company, member, BASE)
        live_engine(self.rule)
        StartupMembership.objects.filter(user=person).update(removed_at=BASE + timedelta(days=3))
        f.reverse(self.rule)
        self.assertEqual(f.held_row("startup.team", member, 1).metadata["revoked_reason"], "teammate_removed")

    def test_live_rotation_recovers_later_independent_activity_for_an_older_join(self):
        from community_chat.volunteer.badges.grants import grant_badge

        member = make_user()
        person, _ = joiner(f.shared_company(member), member, BASE, active=False)
        tomorrow = BASE + timedelta(days=1)
        self.assertEqual(self.rule.scan_live(after=(tomorrow, None), until=tomorrow, limit=10)[0], [])
        grant_badge(person, "hello.attend", source="auto", rule_id="events.first_checkin", rule_version=2,
                    awarded_on=BASE.date(), evidence_ref="synthetic:2", public_reason="Attended the synthetic event.")
        hits, _, _ = self.rule.scan_live(after=(tomorrow, None), until=tomorrow, limit=10)
        self.assertEqual([(hit.user_id, hit.became_true_at, hit.tier) for hit in hits], [(member.pk, BASE, 1)])
