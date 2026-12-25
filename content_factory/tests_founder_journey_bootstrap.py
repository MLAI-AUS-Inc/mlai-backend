"""P1.12 (IF-P1-02): ``founderJourney`` in the company bootstrap and the founder profile.

Released apps read it. It says the same about every startup.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from community_chat import my_startup_views
from content_factory.founder_journey_testing import ALL_P1_FLAGS_ON, make_named_legacy_org, make_new_journey_org
from founder_tools import views as founder_views
from founder_tools.models import VibeRaisingCompany

BOOTSTRAP_URL = "/api/v1/vibe-marketing/bootstrap/"
PROFILE_URL = "/api/v1/founder-tools/profile/"
JOURNEY = {"version": 1, "contractVersion": 2, "cohort": "new_journey", "optInAvailable": False, "staffView": False,
           "copyReadyBeforeVerification": True}


class _Client:
    def setUp(self):
        patcher = patch("founder_tools.services.reconcile_user_slack_id_from_email")
        patcher.start()
        self.addCleanup(patcher.stop)

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def bootstrap(self, built, view="summary"):
        cache.clear()
        response = self.client_for(built.owner).get(BOOTSTRAP_URL, {"view": view, "company_id": str(built.company.pk)})
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        return response.data


class FounderJourneyBootstrapTests(_Client, TestCase):
    def test_every_startup_reads_the_same_in_both_views(self):
        for name, built in (("new", make_new_journey_org("banksia.studio")), ("from before", make_named_legacy_org("talathrive")),
                            ("from before, without a marker", make_named_legacy_org("la_vie", marker=False))):
            for view in ("summary", "full"):
                with self.subTest(name, view=view):
                    self.assertEqual(self.bootstrap(built, view)["founderJourney"], JOURNEY)

    def test_a_startup_without_a_website_gets_the_whole_answer(self):
        user = get_user_model().objects.create_user(email="nodomain@example.test", first_name="Ada")
        client = self.client_for(user)
        with override_settings(**ALL_P1_FLAGS_ON):
            created = client.post("/api/v1/founder-tools/companies/", {
                "name": "Ledger Mates", "shortDescription": "Bookkeeping for tradies", "createNew": True}, format="json")
            self.assertEqual(created.status_code, 200, created.data)
            read = lambda: client.get(BOOTSTRAP_URL, {"company_id": created.data["id"]}).data
            whole = read()
            user.is_staff = True
            user.save(update_fields=["is_staff"])
            for_staff = read()
        self.assertEqual(whole["founderJourney"], JOURNEY)
        self.assertEqual(for_staff["founderJourney"], {**JOURNEY, "staffView": True})
        self.assertEqual(whole["company"]["name"], "Ledger Mates")
        self.assertEqual(whole["startupProfile"]["shortDescription"], "Bookkeeping for tradies")
        self.assertIsInstance(whole["settings"]["authors"], list)
        self.assertIn("defaultAuthorId", whole["settings"])
        self.assertIs(whole["articleCapabilities"]["canPublishArticle"], False)


class FounderJourneyProfileTests(_Client, TestCase):
    def test_profile_lists_every_startup_of_the_account(self):
        built = make_new_journey_org("first.studio")
        older = make_named_legacy_org("talathrive", domain="older.studio")
        VibeRaisingCompany.objects.filter(pk=older.company.pk).update(profile=built.company.profile)
        self.assertEqual(self.client_for(built.owner).get(PROFILE_URL).data["founderJourney"], {
            "version": 1, "contractVersion": 2, "newStartupCohort": "new_journey",
            "companies": {str(built.company.pk): "new_journey", str(older.company.pk): "new_journey"}})

    @override_settings(**ALL_P1_FLAGS_ON)
    def test_the_facade_preserves_owned_profile_and_bootstrap_reads(self):
        self.assertTrue(issubclass(my_startup_views.ProfileView, founder_views.FounderToolsProfileView))
        # Account reads use the facade's ownership-filtered serializer. Verify
        # the persisted HTTP contract rather than delegation to the base getter.
        built = make_new_journey_org("facade-owner.studio")
        foreign = make_new_journey_org("facade-foreign.studio")
        client = self.client_for(built.owner)
        with override_settings(MY_STARTUP_TEAM_ENABLED=False), patch(
                "founder_tools.startup_team.member_companies") as members:
            base_response = client.get(PROFILE_URL)
            facade_response = client.get("/api/v1/my-startup/founder-tools/profile/")
        self.assertEqual(base_response.status_code, 200)
        self.assertEqual(facade_response.status_code, 200)
        self.assertEqual(facade_response.data, base_response.data)
        self.assertEqual({row["id"] for row in facade_response.data["companies"]}, {str(built.company.pk)})
        self.assertNotIn(str(foreign.company.pk), {row["id"] for row in facade_response.data["companies"]})
        self.assertNotIn("teamAvailable", facade_response.data)
        self.assertEqual(facade_response["Cache-Control"], "private, no-store")
        members.assert_not_called()

        duplicate = VibeRaisingCompany.objects.create(
            profile=built.company.profile, organization=foreign.organization,
            name="Historical duplicate", domain=foreign.organization.domain)
        profile = built.company.profile
        profile.active_company = duplicate
        profile.save(update_fields=["active_company"])
        with override_settings(MY_STARTUP_TEAM_ENABLED=False):
            recovered = client.get("/api/v1/my-startup/founder-tools/profile/",
                                   {"company_id": str(duplicate.pk)})
        self.assertEqual(recovered.status_code, 200)
        self.assertEqual({row["id"] for row in recovered.data["companies"]}, {str(built.company.pk)})
        self.assertIsNone(recovered.data["activeCompanyId"])
        self.assertEqual(recovered.data["founderJourney"]["companies"][str(built.company.pk)],
                         facade_response.data["founderJourney"]["companies"][str(built.company.pk)])
        # The facade decorates the shared getter after reading the cached payload.
        # It must preserve both views and the Articles contract for an owned startup.
        for view in ("summary", "full"):
            with self.subTest(view=view), override_settings(MY_STARTUP_TEAM_ENABLED=False):
                params = {"company_id": str(built.company.pk), "view": view}
                base = client.get(BOOTSTRAP_URL, params)
                facade = client.get("/api/v1/my-startup/vibe-marketing/bootstrap/", params)
                self.assertEqual((base.status_code, facade.status_code), (200, 200))
                self.assertEqual(facade.data["company"]["id"], str(built.company.pk))
                for key in ("founderJourney", "articleCapabilities"):
                    self.assertEqual(facade.data[key], base.data[key])
