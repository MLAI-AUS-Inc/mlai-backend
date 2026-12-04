"""Rule ``events.health_hack_diagnosis`` (``hack.diagnosis``, Auto+)."""

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class HealthHackDiagnosisRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["events.health_hack_diagnosis"]
    query_budget = 6

    def create(self, user, at):
        return f.sim_guess(user, at).pk

    def test_an_incorrect_guess_never_counts(self):
        f.sim_guess(make_user(), BASE, correct=False)
        self.assertEqual(self.scan()[0], [])

    def test_an_unlinked_guess_with_a_matching_email_never_counts(self):
        member = make_user()
        guess = f.sim_guess(None, BASE)
        type(guess).objects.filter(pk=guess.pk).update(email=member.email, claimed_at=BASE)
        self.assertEqual(self.scan()[0], [])
