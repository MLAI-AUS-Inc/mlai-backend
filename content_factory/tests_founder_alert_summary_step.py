"""The 9 am summary reads the founder's own next step from the real journey (DB)."""
from django.test import TestCase, override_settings

from content_factory.founder_alert_summary import founder_step
from content_factory.founder_journey_testing import make_new_journey_org
from content_factory.self_heal_testing import ALL_FLAGS_ON


@override_settings(**ALL_FLAGS_ON)
class FounderStepTests(TestCase):
    def test_a_new_startup_without_a_website_is_the_founders_turn(self):
        built = make_new_journey_org()
        step = founder_step(built.organization.pk)
        self.assertTrue(step, "a fresh startup has a founder step")

    def test_unknown_organization_has_no_step(self):
        self.assertIsNone(founder_step(987654321))
