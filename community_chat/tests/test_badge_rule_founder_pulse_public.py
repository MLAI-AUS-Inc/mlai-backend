"""Rule ``founder.pulse_public`` (``pulse.public``)."""


from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, make_user, organisation,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class PulsePublicRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.pulse_public"]
    query_budget = 6

    def create(self, user, at):
        return f.approval(user, at, audience=("public",)).pk

    def test_community_and_just_me_updates_never_count(self):
        f.approval(make_user(), BASE, audience=("community",))
        f.approval(make_user(), BASE, audience=("just_me",))
        self.assertEqual(self.scan()[0], [])

    def test_test_organisations_are_excluded(self):
        org = organisation()
        f.approval(make_user(), BASE, audience=("public",), org=org)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])
