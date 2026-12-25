"""What a founder's comments taught the writer: every new article follows these rules until the founder takes one back."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from content_factory import vibe_marketing_views as views
from content_factory.models import ContentFactoryHealingPromotionState, ContentFactoryHealingRecord, OrganizationContentConfig
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization

RULES = "/api/v1/vibe-marketing/learned-rules/"


class LearnedRulesTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="founder-rules@example.com", password="password", role="participant")
        profile = VibeRaisingProfile.objects.create(user=user, role=VibeRaisingProfile.ROLE_FOUNDER)
        self.organization = Organization.objects.create(name="MLAI", domain="mlai.au")
        profile.active_company = VibeRaisingCompany.objects.create(
            profile=profile, organization=self.organization, name="MLAI", domain="mlai.au", registered=True)
        profile.save(update_fields=["active_company", "updated_at"])
        OrganizationContentConfig.objects.create(organization=self.organization)
        self.client = APIClient()
        self.client.force_authenticate(user=user)

    def rule(self, words, *, organization=None, state=ContentFactoryHealingPromotionState.PROMOTED, scope="durable_preference"):
        organization = organization or self.organization
        return ContentFactoryHealingRecord.objects.create(
            organization=organization, domain=organization.domain, failure_kind="article_component_feedback",
            failure_family_key=words[:60], promotion_state=state,
            normalized_failure={"component_label": "Hero", "comment": "Less stocky, please.",
                                "distilled": {"scope": scope, "rule": words}})

    def test_the_list_leaves_out_what_was_taken_back(self):
        rule = self.rule("Prefer brand illustrations over stock photography.")
        self.rule("One off fix.", state=ContentFactoryHealingPromotionState.ARCHIVED, scope="one_off")

        listed = self.client.get(RULES).data["rules"]

        self.assertEqual([(row["id"], row["rule"], row["scope"], row["status"], row["componentLabel"], row["sourceComment"]) for row in listed],
                         [(rule.id, "Prefer brand illustrations over stock photography.", "durable_preference", "promoted", "Hero",
                           "Less stocky, please.")])
        everything = self.client.get(RULES, {"include_archived": "1"}).data["rules"]
        self.assertEqual({(row["scope"], row["status"]) for row in everything},
                         {("durable_preference", "promoted"), ("one_off", "archived")})

    def test_taking_a_rule_back_asks_nothing_of_the_writer(self):
        rule = self.rule("Keep hero headlines under eight words.")

        with patch.object(views, "http_client") as writer:
            response = self.client.delete(f"{RULES}{rule.id}/")

        self.assertEqual((response.status_code, response.data["rule"]["status"]), (200, "archived"))
        self.assertEqual(writer.method_calls, [])
        rule.refresh_from_db()
        self.assertEqual(rule.promotion_state, ContentFactoryHealingPromotionState.ARCHIVED)
        self.assertTrue(rule.promoted_payload["retracted_at"])

    def test_another_startup_s_rules_are_out_of_reach(self):
        other = self.rule("Other site rule.", organization=Organization.objects.create(name="Other", domain="other.com"))

        self.assertEqual(self.client.get(RULES).data["rules"], [])
        self.assertEqual(self.client.delete(f"{RULES}{other.id}/").status_code, 404)
        other.refresh_from_db()
        self.assertEqual(other.promotion_state, ContentFactoryHealingPromotionState.PROMOTED)
