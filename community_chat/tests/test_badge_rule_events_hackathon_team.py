"""Rule ``events.hackathon_team`` (``hack.team``, Auto+)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class HackathonTeamRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["events.hackathon_team"]
    query_budget = 10

    def create(self, user, at):
        return f"generic_hackathons.generichackathonteamjoin:{f.generic_join(user, at).pk}"

    def test_a_health_hack_team_join_counts(self):
        member = make_user()
        row = f.hospital_join(member, BASE)
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.evidence_ref) for hit in hits],
                         [(member.pk, f"hospital.teamjoin:{row.pk}")])

    def test_leading_a_team_counts_from_its_creation(self):
        member = make_user()
        team = f.generic_team(member, BASE)
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.evidence_ref) for hit in hits],
                         [(member.pk, f"generic_hackathons.generichackathonteam:{team.pk}")])

    def test_a_leaderless_team_counts_for_nobody(self):
        f.generic_team(None, BASE)
        self.assertEqual(self.scan()[0], [])

    def test_a_second_team_is_not_a_second_first(self):
        member = make_user()
        f.generic_team(member, BASE)
        f.hospital_join(member, BASE + timedelta(days=2))
        self.assertEqual(self.scan(after=(BASE + timedelta(days=1), None))[0], [])
