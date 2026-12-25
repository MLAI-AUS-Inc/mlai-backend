"""P1.12 (IF-P1-02): ``founderJourney`` in the company bootstrap and the founder profile.

The key is present only while V2 is on, and then it says the same about every startup.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from community_chat import my_startup_views
from content_factory.founder_journey_testing import (
    ALL_P1_FLAGS_ON, P1_FLAG_NAMES, make_named_legacy_org, make_new_journey_org,
)
from founder_tools import views as founder_views
from founder_tools.models import VibeRaisingCompany

BOOTSTRAP_URL = "/api/v1/vibe-marketing/bootstrap/"
PROFILE_URL = "/api/v1/founder-tools/profile/"
FLAGS_OFF = {name: False for name in P1_FLAG_NAMES}
WITHOUT_V2 = {**ALL_P1_FLAGS_ON, "MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED": False}
JOURNEY = {"version": 1, "contractVersion": 2, "cohort": "new_journey", "optInAvailable": False, "staffView": False,
           "copyReadyBeforeVerification": True}
# Wall-clock fields that move between two reads of the same state.
_VOLATILE = {"generatedAt", "serverTime", "checkedAt", "fetchedAt", "elapsedMs", "durationMs", "now"}


def _unsigned(url):
    """A Google connect URL without its per-request signed connect ticket."""
    from urllib.parse import parse_qsl, urlencode, urlsplit
    parts = urlsplit(str(url or ""))
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query) if key not in {"state", "ticket"}])
    return parts._replace(query=query).geturl()


def _stable(value):
    if isinstance(value, dict):
        return {key: (_unsigned(item) if key == "connectUrl" else _stable(item))
                for key, item in value.items() if key not in _VOLATILE}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


class _Client:
    def setUp(self):
        patcher = patch("founder_tools.services.reconcile_user_slack_id_from_email")
        patcher.start()
        self.addCleanup(patcher.stop)

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def bootstrap(self, built, view="summary", settings=FLAGS_OFF):
        cache.clear()
        with override_settings(**settings):
            response = self.client_for(built.owner).get(
                BOOTSTRAP_URL, {"view": view, "company_id": str(built.company.pk)})
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data["articleSetupExperience"], 2)
        return response.data


class FounderJourneyBootstrapTests(_Client, TestCase):
    @override_settings(ARTICLES_GITHUB_OWNER_APPROVAL_PICKUP_ENABLED=True, VIBE_MARKETING_BOOTSTRAP_CACHE_SECONDS=60)
    def test_owner_wait_only_shows_current_requester_and_company_without_logins(self):
        from integrations.services import github_owner_requests
        built = make_new_journey_org("owner-approval.studio")
        client = self.client_for(built.owner)
        params = {"company_id": str(built.company.pk)}
        for actor, company, visible in (
                (built.owner.pk, built.company.pk, "waiting"),
                (built.owner.pk + 1, built.company.pk, None),
                (built.owner.pk, "other-company", None)):
            github_owner_requests.record_request(organization=built.organization, user_id=actor,
                                                 company_id=company, github_logins=("undisclosed-login",))
            with self.subTest(actor=actor, company=company):
                response = client.get(BOOTSTRAP_URL, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["articleGithubOwnerApproval"], visible)
                self.assertNotIn("undisclosed-login", str(response.data))

    def test_present_with_v2_on_in_both_views_and_absent_with_v2_off(self):
        for name, built in (("new", make_new_journey_org("banksia.studio")), ("from before", make_named_legacy_org("talathrive")),
                            ("from before, without a marker", make_named_legacy_org("la_vie", marker=False))):
            for view in ("summary", "full"):
                with self.subTest(name, view=view):
                    self.assertEqual(self.bootstrap(built, view, ALL_P1_FLAGS_ON)["founderJourney"], JOURNEY)
                    self.assertNotIn("founderJourney", self.bootstrap(built, view, WITHOUT_V2))
                    self.assertNotIn("founderJourney", self.bootstrap(built, view, FLAGS_OFF))

    def test_a_cached_bootstrap_follows_the_kill_switch_on_the_next_read(self):
        built = make_new_journey_org("cached.studio")
        client = self.client_for(built.owner)
        cache.clear()
        with override_settings(**ALL_P1_FLAGS_ON, VIBE_MARKETING_BOOTSTRAP_CACHE_SECONDS=60):
            first = client.get(BOOTSTRAP_URL, {"company_id": str(built.company.pk)}).data
        with override_settings(**WITHOUT_V2, VIBE_MARKETING_BOOTSTRAP_CACHE_SECONDS=60):
            second = client.get(BOOTSTRAP_URL, {"company_id": str(built.company.pk)}).data
        self.assertIn("founderJourney", first)
        self.assertNotIn("founderJourney", second)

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
        with override_settings(**WITHOUT_V2):
            off = read()
        self.assertEqual(whole["founderJourney"], JOURNEY)
        self.assertEqual(for_staff["founderJourney"], {**JOURNEY, "staffView": True})
        self.assertNotIn("founderJourney", off)
        for answer in (whole, off):
            self.assertEqual(answer["company"]["name"], "Ledger Mates")
            self.assertEqual(answer["startupProfile"]["shortDescription"], "Bookkeeping for tradies")
            self.assertIsInstance(answer["settings"]["authors"], list)
            self.assertIn("defaultAuthorId", answer["settings"])
            self.assertIs(answer["articleCapabilities"]["canPublishArticle"], False)


class FounderJourneyProfileTests(_Client, TestCase):
    def test_profile_lists_every_startup_of_the_account(self):
        built = make_new_journey_org("first.studio")
        older = make_named_legacy_org("talathrive", domain="older.studio")
        VibeRaisingCompany.objects.filter(pk=older.company.pk).update(profile=built.company.profile)
        client = self.client_for(built.owner)
        with override_settings(**ALL_P1_FLAGS_ON):
            on = client.get(PROFILE_URL).data
        with override_settings(**WITHOUT_V2):
            off = client.get(PROFILE_URL).data
        self.assertEqual(on["founderJourney"], {
            "version": 1, "contractVersion": 2, "newStartupCohort": "new_journey",
            "companies": {str(built.company.pk): "new_journey", str(older.company.pk): "new_journey"}})
        self.assertNotIn("founderJourney", off)
        self.assertEqual({key: value for key, value in on.items() if key != "founderJourney"}, off)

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
            with self.subTest(view=view), override_settings(MY_STARTUP_TEAM_ENABLED=False,
                                                          ARTICLES_RECOVERY_ENABLED=False):
                params = {"company_id": str(built.company.pk), "view": view}
                base = client.get(BOOTSTRAP_URL, params)
                facade = client.get("/api/v1/my-startup/vibe-marketing/bootstrap/", params)
                self.assertEqual((base.status_code, facade.status_code), (200, 200))
                self.assertEqual(facade.data["articleSetupExperience"], 2)
                self.assertEqual(facade.data["company"]["id"], str(built.company.pk))
                self.assertNotIn("articleRecoveryEnabled", facade.data)
                for key in ("founderJourney", "websiteJourney", "articleCapabilities"):
                    self.assertEqual(_stable(facade.data[key]), _stable(base.data[key]))
