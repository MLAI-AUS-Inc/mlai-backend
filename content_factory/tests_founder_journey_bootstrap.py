"""P1.12 (IF-P1-02, G1): ``founderJourney`` in the company bootstrap and the founder profile.

The key is additive and present only while V2 is on. For each of the five
named legacy organisations, the bootstrap with every P1 flag on equals the
flags-off bootstrap apart from that key, whose cohort is legacy.
"""
from copy import deepcopy
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from community_chat import my_startup_views
from content_factory.founder_journey_testing import (
    ALL_P1_FLAGS_ON, LEGACY_CREATED_AT, P1_FLAG_NAMES, make_named_legacy_org, make_new_journey_org,
)
from founder_tools import views as founder_views
from founder_tools.models import VibeRaisingCompany

BOOTSTRAP_URL = "/api/v1/vibe-marketing/bootstrap/"
PROFILE_URL = "/api/v1/founder-tools/profile/"
FLAGS_OFF = {name: False for name in P1_FLAG_NAMES}
WITHOUT_V2 = {**ALL_P1_FLAGS_ON, "MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED": False}
NAMED = ("talathrive", "vyavos", "pawshare", "la_vie", "mlai")
# The owner of a legacy org is offered the opt-in once MY_STARTUP_FOUNDER_JOURNEY_OPT_IN_ENABLED is on.
LEGACY_JOURNEY = {"version": 1, "cohort": "legacy", "optInAvailable": True, "staffView": False,
                  "copyReadyBeforeVerification": False}
# Wall-clock fields that move between two reads of the same state.
_VOLATILE = {"generatedAt", "serverTime", "checkedAt", "fetchedAt", "elapsedMs", "durationMs", "now"}


def _unsigned(url):
    """A Google connect URL without its per-request signed connect ticket."""
    from urllib.parse import parse_qsl, urlencode, urlsplit
    parts = urlsplit(str(url or ""))
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query) if key not in {"state", "ticket"}])
    return parts._replace(query=query).geturl()


def _differences(left, right, path=""):
    """Paths where two payloads differ, for a readable failure."""
    if isinstance(left, dict) and isinstance(right, dict):
        return [item for key in sorted(set(left) | set(right))
                for item in _differences(left.get(key), right.get(key), f"{path}.{key}")]
    if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        return [item for index, pair in enumerate(zip(left, right))
                for item in _differences(*pair, f"{path}[{index}]")]
    return [] if left == right else [path]


def _without_article_live(paths, payload):
    """Drop the one deliberate legacy change: plan C14's ``articleLive`` state.

    ``ARTICLES_LIVE_URL_VERIFICATION_ENABLED`` is one of the P1 switches and,
    once on, reports each written article's live state for every cohort. Only
    that key may move, and only to a founder-safe state.
    """
    for topic in payload.get("writtenTopics") or []:
        live = topic.get("articleLive")
        if live is not None:
            assert live.get("state") in {"live", "checking", "not_live"}, live
    return [path for path in paths if not path.endswith(".articleLive")]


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
        built = make_new_journey_org("banksia.studio")
        for view in ("summary", "full"):
            with self.subTest(view):
                on = self.bootstrap(built, view, ALL_P1_FLAGS_ON)
                self.assertEqual(on["founderJourney"], {
                    "version": 1, "contractVersion": 2, "cohort": "new_journey", "optInAvailable": False, "staffView": False,
                    "copyReadyBeforeVerification": True})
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

    def test_the_no_domain_bootstrap_carries_it_too(self):
        user = get_user_model().objects.create_user(email="nodomain@example.test", first_name="Ada")
        client = self.client_for(user)
        # be-start's IF-P1-08 gives a new-journey no-website startup the real
        # bootstrap; this test pins the without-domain serializer, so keep that off.
        with override_settings(**{**ALL_P1_FLAGS_ON, "MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED": False}):
            created = client.post("/api/v1/founder-tools/companies/", {"name": "Ledger Mates", "createNew": True},
                                  format="json")
            self.assertEqual(created.status_code, 200, created.data)
            on = client.get(BOOTSTRAP_URL, {"company_id": created.data["id"]}).data
        with override_settings(**WITHOUT_V2):
            off = client.get(BOOTSTRAP_URL, {"company_id": created.data["id"]}).data
        self.assertEqual(on["founderJourney"]["cohort"], "new_journey")
        self.assertNotIn("founderJourney", off)
        self.assertEqual({key: value for key, value in on.items() if key != "founderJourney"}, off)

    def test_the_no_domain_bootstrap_reads_no_viewer_with_v2_off_and_the_request_viewer_with_it_on(self):
        from content_factory import vibe_marketing_views as views
        user = get_user_model().objects.create_user(email="viewer@example.test", first_name="Ada")
        client = self.client_for(user)
        with override_settings(**ALL_P1_FLAGS_ON):
            created = client.post("/api/v1/founder-tools/companies/", {"name": "Ledger Mates", "createNew": True},
                                  format="json")
        company = VibeRaisingCompany.objects.select_related("organization").get(pk=created.data["id"])
        staff = get_user_model().objects.create_user(email="staff@example.test", is_staff=True)
        with override_settings(**WITHOUT_V2), patch("content_factory.founder_journey_cohort.public_payload") as payload:
            views._serialize_bootstrap_without_domain(company)
        payload.assert_not_called()
        with override_settings(**ALL_P1_FLAGS_ON):
            as_staff = views._serialize_bootstrap_without_domain(company, user=staff)
            as_owner = views._serialize_bootstrap_without_domain(company)
        self.assertIs(as_staff["founderJourney"]["staffView"], True)
        self.assertIs(as_owner["founderJourney"]["staffView"], False)

    def assert_named_org_unchanged(self, name, marker):
        built = make_named_legacy_org(name, marker=marker)
        for view in ("summary", "full"):
            with self.subTest(view=view):
                # The new-journey P1 switches leave a legacy bootstrap as it was.
                # Plan step 7's all-cohorts no-workflow switch is the one deliberate
                # change, checked on its own below.
                cohort_only = {"ARTICLES_NO_WORKFLOW_ALL_COHORTS_ENABLED": False}
                before = _stable(self.bootstrap(built, view, {**FLAGS_OFF, **cohort_only}))
                after = _stable(self.bootstrap(built, view, {**ALL_P1_FLAGS_ON, **cohort_only}))
                without_v2 = _stable(self.bootstrap(built, view, {**WITHOUT_V2, **cohort_only}))
                self.assertNotIn("founderJourney", before)
                self.assertEqual(after.pop("founderJourney"), LEGACY_JOURNEY)
                self.assertEqual(_without_article_live(_differences(after, before), after), [])
                self.assertEqual(_without_article_live(_differences(without_v2, before), without_v2), [])
                # By default a legacy site is no longer asked for workflow grants;
                # nothing else in its bootstrap moves.
                no_workflow = _stable(self.bootstrap(built, view, ALL_P1_FLAGS_ON))
                no_workflow.pop("founderJourney")
                for path in _without_article_live(_differences(no_workflow, before), no_workflow):
                    self.assertTrue(any(part in path for part in (".prerequisites.permissions.", ".proofContract.requirements", ".steps[")), path)


def _named_org_test(name, marker):
    def test(self):
        self.assert_named_org_unchanged(name, marker)
    test.__doc__ = f"G1: {name} ({'report_apply marker' if marker else 'no marker'}) keeps its bootstrap."
    return test


for _name in NAMED:
    for _marker in (True, False):
        setattr(FounderJourneyBootstrapTests,
                f"test_named_legacy_bootstrap_unchanged_{_name}_{'marker' if _marker else 'no_marker'}",
                _named_org_test(_name, _marker))


class FounderJourneyProfileTests(_Client, TestCase):
    def test_profile_lists_every_new_journey_company_and_no_legacy_one(self):
        from organizations.models import Organization

        built = make_new_journey_org("first.studio")
        second = make_new_journey_org("second.studio", marker=False)  # launch window only
        VibeRaisingCompany.objects.filter(pk=second.company.pk).update(profile=built.company.profile)
        legacy_org = Organization.objects.create(domain="older.studio", name="Older")
        Organization.objects.filter(pk=legacy_org.pk).update(created_at=LEGACY_CREATED_AT)
        legacy = VibeRaisingCompany.objects.create(profile=built.company.profile, organization=legacy_org,
                                                   name="Older", domain="older.studio")
        client = self.client_for(built.owner)
        with override_settings(**ALL_P1_FLAGS_ON):
            on = client.get(PROFILE_URL).data
        with override_settings(**WITHOUT_V2):
            off = client.get(PROFILE_URL).data
        self.assertEqual(on["founderJourney"]["version"], 1)
        self.assertEqual(on["founderJourney"]["newStartupCohort"], "new_journey")
        self.assertEqual(on["founderJourney"]["companies"], {
            str(built.company.pk): "new_journey", str(second.company.pk): "new_journey"})
        self.assertNotIn(str(legacy.pk), on["founderJourney"]["companies"])
        self.assertNotIn("founderJourney", off)
        self.assertEqual({key: value for key, value in on.items() if key != "founderJourney"}, off)

    def test_named_legacy_owner_profile_lists_no_company(self):
        built = make_named_legacy_org("talathrive")
        with override_settings(**ALL_P1_FLAGS_ON):
            data = self.client_for(built.owner).get(PROFILE_URL).data
        self.assertEqual(data["founderJourney"]["companies"], {})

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
