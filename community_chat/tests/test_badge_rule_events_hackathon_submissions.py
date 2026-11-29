"""Rule ``events.hackathon_submissions`` (``hack.submit, tiers 1, 3 and 5``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class HackathonSubmissionsRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["events.hackathon_submissions"]
    expected_tier = 1
    query_budget = 12

    def create(self, user, at):
        return f"esafety.submission:{f.esafety_submission(user, at).pk}"

    def test_distinct_hackathons_across_the_three_sources(self):
        member = make_user()
        f.esafety_submission(member, BASE)
        f.esafety_submission(member, BASE + timedelta(days=1))           # the same hackathon again
        f.generic_submission(member, BASE + timedelta(days=2))
        third = f.hospital_submission(member, BASE + timedelta(days=3))
        hits = self.scan()[0]
        self.assertEqual([(hit.tier, hit.evidence_ref.split(":")[0]) for hit in hits],
                         [(1, "esafety.submission"), (3, "hospital.submission")])
        self.assertEqual(hits[1].evidence_ref, f"hospital.submission:{third.pk}")

    def test_two_teams_in_one_generic_hackathon_are_one_hackathon(self):
        member = make_user()
        first = f.generic_submission(member, BASE)
        f.generic_submission(member, BASE + timedelta(days=1), hackathon=first.hackathon)
        self.assertEqual([hit.tier for hit in self.scan()[0]], [1])
