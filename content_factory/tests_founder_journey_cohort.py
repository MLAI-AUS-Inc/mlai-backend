"""Every startup has the same founder journey, and the marker it keeps on a startup (IF-P1-01, IF-P1-02).

Until 24 December 2026 there were two groups of startups, and the older one kept the older screens. The tests with
one of the five startups from before prove that nothing asks for the group any more: not their marker that says
``legacy``, not a missing one, not their history.
"""
import json
from datetime import timedelta
from unittest import mock
from uuid import uuid4

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from core.models import User
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization

from . import editorial_catalog
from . import founder_journey_cohort as cohorts
from .founder_journey_testing import (
    ALL_P1_FLAGS_ON, LEGACY_CREATED_AT, NAMED_LEGACY_ORGS, P1_SETTING_DEFAULTS, make_history_free_org,
    make_named_legacy_org, make_new_journey_org,
)
from .models import OrganizationContentConfig
from .services import island_refresh_scheduler
from .website_models import WebsiteConnection, WebsiteConnectionTarget

FLAGS = ALL_P1_FLAGS_ON
V2_OFF = {**ALL_P1_FLAGS_ON, "MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED": False}


def _set_marker(config, marker):
    strategy = dict(config.pillar_strategy or {})
    strategy[cohorts.MARKER_KEY] = marker
    config.pillar_strategy = strategy
    config.save(update_fields=["pillar_strategy", "updated_at"])


def _org(domain=None, *, created_at=None, config=True):
    org = Organization.objects.create(domain=domain or f"org-{uuid4().hex[:8]}.example.test", name="Org")
    if created_at is not None:
        Organization.objects.filter(pk=org.pk).update(created_at=created_at)
        org.refresh_from_db()
    if config:
        OrganizationContentConfig.objects.create(organization=org)
    return org


def _config(org):
    return OrganizationContentConfig.objects.get(organization=org)


@override_settings(**FLAGS)
class WhoHasItTests(TestCase):
    def test_every_saved_startup_has_it_whatever_its_marker_or_history(self):
        built = [make_new_journey_org(), make_new_journey_org(marker=False), make_history_free_org()]
        for name in NAMED_LEGACY_ORGS:
            built.append(make_named_legacy_org(name))
            built.append(make_named_legacy_org(name, marker=False, domain=f"{name}-no-marker.example.test"))
        for one in built:
            with self.subTest(domain=one.organization.domain):
                self.assertTrue(cohorts.is_new_journey(one.organization))
        self.assertTrue(cohorts.is_new_journey(_org(created_at=LEGACY_CREATED_AT, config=False)))

    def test_nothing_is_read_to_know_it(self):
        org = make_named_legacy_org("pawshare").organization
        with self.assertNumQueries(0):
            self.assertTrue(cohorts.is_new_journey(org))

    def test_nobody_has_it_while_the_switch_is_off(self):
        orgs = (make_new_journey_org().organization, make_named_legacy_org("la_vie").organization)
        with override_settings(**V2_OFF):
            for org in orgs:
                self.assertFalse(cohorts.is_new_journey(org))

    def test_a_startup_that_is_not_saved_has_none(self):
        self.assertFalse(cohorts.is_new_journey(None))
        self.assertFalse(cohorts.is_new_journey(Organization(domain="unsaved.example.test")))

    def test_live_marker_reads_ignore_cached_config_and_unrelated_repository_payloads(self):
        org = _org()
        stale = _config(org)
        org._state.fields_cache["content_config"] = stale
        payload = OrganizationContentConfig._meta.get_field("scan_artifact_cache")
        for value in ("first", "second"):
            OrganizationContentConfig.objects.filter(pk=stale.pk).update(
                pillar_strategy={cohorts.MARKER_KEY: cohorts._base_marker(value)})
            with mock.patch.object(payload, "from_db_value",
                                   side_effect=AssertionError("Unrelated repository payload was loaded")):
                with self.assertNumQueries(1):
                    self.assertEqual(cohorts.read_marker(org)["assignedBy"], value)


@override_settings(**FLAGS)
class PayloadTests(TestCase):
    def test_the_switch_hides_payloads_but_keeps_the_raw_marker(self):
        built = make_new_journey_org()
        with override_settings(MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED=False):
            self.assertIsNone(cohorts.public_payload(built.owner))
            self.assertIsNone(cohorts.account_payload(built.owner))
            self.assertEqual(cohorts.read_marker(built.organization)["cohort"], cohorts.NEW_JOURNEY)

    def test_public_payload_shapes(self):
        founder = User.objects.create_user(email="founder@synthetic.example.test")
        self.assertEqual(cohorts.public_payload(founder), {
            "version": 1, "contractVersion": 2, "cohort": "new_journey", "optInAvailable": False, "staffView": False,
            "copyReadyBeforeVerification": True})
        self.assertFalse(cohorts.public_payload(None)["staffView"])
        staff = User.objects.create_user(email="staff@synthetic.example.test", is_staff=True)
        self.assertTrue(cohorts.public_payload(staff)["staffView"])
        with override_settings(ARTICLES_COPY_READY_BEFORE_VERIFICATION_ENABLED=False):
            self.assertFalse(cohorts.public_payload(founder)["copyReadyBeforeVerification"])

    def test_account_payload_lists_every_company_of_the_account(self):
        new = make_new_journey_org()
        profile = new.owner.vibe_raising_profile
        older_org = make_history_free_org(owner=False).organization
        older = VibeRaisingCompany.objects.create(profile=profile, organization=older_org, name="Old",
                                                  domain=older_org.domain)
        bare = VibeRaisingCompany.objects.create(profile=profile, organization=None, name="No organisation yet")
        self.assertEqual(cohorts.account_payload(new.owner), {
            "version": 1, "contractVersion": 2, "newStartupCohort": "new_journey",
            "companies": {str(pk): "new_journey" for pk in (new.company.pk, older.pk, bare.pk)}})
        from_before = make_named_legacy_org("la_vie")
        self.assertEqual(cohorts.account_payload(from_before.owner)["companies"],
                         {str(from_before.company.pk): "new_journey"})

    def test_account_payload_of_somebody_without_a_startup(self):
        nobody = User.objects.create_user(email="nobody@synthetic.example.test")
        for user in (nobody, None):
            self.assertEqual(cohorts.account_payload(user),
                             {"version": 1, "newStartupCohort": "new_journey", "companies": {}})


@override_settings(**FLAGS)
class UpdateMarkerTests(TestCase):
    def test_merges_only_allowlisted_keys_and_keeps_the_rest(self):
        built = make_new_journey_org()
        config = built.config
        strategy = dict(config.pillar_strategy)
        strategy.update(pillars=[{"slug": "a"}], startup_profile_details={"x": 1}, founder_first_profile={"y": 2})
        config.pillar_strategy = strategy
        config.save()
        before = json.dumps({k: v for k, v in strategy.items() if k != cohorts.MARKER_KEY}, sort_keys=True)
        old_marker = cohorts.read_marker(built.organization)
        marker = cohorts.update_marker(built.organization, github_return={"reason": "connected", "at": "t"},
            publish_automatically=None, owner_click_required=True,
            setup_approval={"runId": "r", "merge": "manual", "at": "t", "by": 1})
        self.assertEqual(marker["githubReturn"], {"reason": "connected", "at": "t"})
        self.assertTrue(marker["ownerClickRequired"])
        self.assertEqual(marker["setupApproval"]["merge"], "manual")
        self.assertIsNone(marker["publishAutomatically"])
        for key in ("cohort", "assignedAt", "assignedBy", "createdCompanyId"):
            self.assertEqual(marker[key], old_marker[key], key)
        stored = _config(built.organization).pillar_strategy
        self.assertEqual(json.dumps({k: v for k, v in stored.items() if k != cohorts.MARKER_KEY}, sort_keys=True), before)
        self.assertEqual(stored[cohorts.MARKER_KEY], marker)
        # Only the arguments passed change.
        again = cohorts.update_marker(built.organization, owner_click_required=False)
        self.assertEqual(again["githubReturn"], {"reason": "connected", "at": "t"})
        self.assertFalse(again["ownerClickRequired"])
        with self.assertRaises(TypeError):
            cohorts.update_marker(built.organization, cohort="legacy")

    def test_a_startup_from_before_keeps_the_marker_it_has(self):
        built = make_named_legacy_org("talathrive")
        old_marker = cohorts.read_marker(built.organization)
        marker = cohorts.update_marker(built.organization, github_return={"reason": "connected", "at": "t"})
        self.assertEqual(marker, {**old_marker, "githubReturn": {"reason": "connected", "at": "t"}})
        self.assertEqual(cohorts.read_marker(built.organization), marker)

    def test_a_startup_without_a_marker_gets_one_at_its_first_use(self):
        for built in (make_named_legacy_org("vyavos", marker=False), make_history_free_org()):
            with self.subTest(domain=built.organization.domain):
                marker = cohorts.update_marker(built.organization, owner_click_required=True)
                self.assertEqual((marker["version"], marker["cohort"], marker["assignedBy"]),
                                 (1, "new_journey", "first_use"))
                self.assertTrue(marker["ownerClickRequired"])
                self.assertEqual(cohorts.read_marker(built.organization), marker)

    def test_a_malformed_marker_is_replaced_by_a_valid_one(self):
        for bad in ("new_journey", ["new_journey"], {"cohort": "new_journey"}, {"version": 2, "cohort": "new_journey"},
                    {"version": "1", "cohort": "new_journey"}, {"version": True, "cohort": "new_journey"}):
            with self.subTest(marker=bad):
                org = _org()
                _set_marker(_config(org), bad)
                marker = cohorts.update_marker(org, owner_click_required=True)
                self.assertEqual((marker["version"], marker["assignedBy"]), (1, "first_use"))
                self.assertIs(type(marker["version"]), int)

    def test_a_missing_config_is_created(self):
        org = _org(config=False)
        marker = cohorts.update_marker(org, owner_click_required=True)
        self.assertEqual(_config(org).pillar_strategy[cohorts.MARKER_KEY], marker)

    def test_while_the_switch_is_off_only_a_startup_with_a_marker_is_written_to(self):
        marked = make_new_journey_org()
        unmarked, bare = make_history_free_org(), _org(config=False)
        with override_settings(MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED=False):
            self.assertTrue(cohorts.update_marker(marked.organization, owner_click_required=True)["ownerClickRequired"])
            for org in (unmarked.organization, bare):
                self.assertIsNone(cohorts.update_marker(org, owner_click_required=True))
        self.assertTrue(cohorts.read_marker(marked.organization)["ownerClickRequired"])
        self.assertIsNone(cohorts.read_marker(unmarked.organization))
        self.assertFalse(OrganizationContentConfig.objects.filter(organization=bare).exists())

    def test_nothing_to_write_to(self):
        self.assertIsNone(cohorts.update_marker(None, owner_click_required=True))
        self.assertIsNone(cohorts.update_marker(Organization(domain="unsaved.example.test"), owner_click_required=True))


@override_settings(**FLAGS)
class MarkCreatedTests(TestCase):
    def test_remembers_the_press_that_created_the_startup(self):
        for org in (_org(), _org(config=False)):
            cohorts.mark_created(org, company_id="c-1", create_key_sha256="f" * 64)
            marker = cohorts.read_marker(org)
            self.assertEqual((marker["cohort"], marker["assignedBy"]), ("new_journey", "create"))
            self.assertEqual((marker["createKeySha256"], marker["createdCompanyId"]), ("f" * 64, "c-1"))

    def test_a_startup_that_has_a_marker_keeps_its_own(self):
        built = make_named_legacy_org("mlai")
        before = cohorts.read_marker(built.organization)
        cohorts.mark_created(built.organization, company_id="c-2", create_key_sha256="e" * 64)
        self.assertEqual(cohorts.read_marker(built.organization), before)

    def test_writes_nothing_while_the_switch_is_off(self):
        org = _org(config=False)
        with override_settings(MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED=False):
            cohorts.mark_created(org, company_id="c-3")
        self.assertFalse(OrganizationContentConfig.objects.filter(organization=org).exists())

    def test_find_company_for_create_key(self):
        key = "a" * 64
        built = make_new_journey_org(create_key_sha256=key)
        profile = built.owner.vibe_raising_profile
        self.assertEqual(cohorts.find_company_for_create_key(profile, key), built.company)
        self.assertIsNone(cohorts.find_company_for_create_key(profile, "b" * 64))
        other = make_new_journey_org(create_key_sha256=key)
        self.assertEqual(cohorts.find_company_for_create_key(other.owner.vibe_raising_profile, key), other.company)
        stranger = VibeRaisingProfile.objects.create(user=User.objects.create_user(email="s@synthetic.example.test"),
                                                     role="founder")
        self.assertIsNone(cohorts.find_company_for_create_key(stranger, key))
        config = _config(built.organization)
        marker = dict(config.pillar_strategy[cohorts.MARKER_KEY])
        marker["assignedAt"] = (timezone.now() - timedelta(hours=25)).isoformat()
        _set_marker(config, marker)
        self.assertIsNone(cohorts.find_company_for_create_key(profile, key))
        self.assertEqual(cohorts.find_company_for_create_key(profile, key, within_hours=48), built.company)


class WebsitePredicateTests(TestCase):
    def setUp(self):
        self.org = _org()

    def test_website_predicates(self):
        for domain, expected in (("example.test", True), ("startup-12.invalid", False), ("", False),
                                 ("Startup-12.INVALID", False)):
            with self.subTest(domain=domain):
                self.assertEqual(cohorts.organization_has_website(Organization(domain=domain)), expected)
        self.assertFalse(cohorts.organization_has_website(None))
        connected = WebsiteConnection.objects.create(organization=self.org, github_repo="e/r",
                                                     state=WebsiteConnection.State.CONNECTED)
        target = WebsiteConnectionTarget.objects.create(connection=connected, target_key="articles", generation=1)
        self.assertFalse(cohorts.has_connected_website(self.org))  # unverified
        target.verified_at = timezone.now()
        target.save()
        self.assertTrue(cohorts.has_connected_website(self.org))
        for state in (WebsiteConnection.State.PAUSED, WebsiteConnection.State.DISCONNECTED, WebsiteConnection.State.REVOKED):
            with self.subTest(state=state):
                WebsiteConnection.objects.filter(pk=connected.pk).update(state=state)
                self.assertFalse(cohorts.has_connected_website(self.org))

    def test_only_the_current_generation_counts(self):
        connection_row = WebsiteConnection.objects.create(organization=self.org, github_repo="e/r", generation=2,
                                                          state=WebsiteConnection.State.CONNECTED)
        WebsiteConnectionTarget.objects.create(connection=connection_row, target_key="articles", generation=1,
                                               verified_at=timezone.now() - timedelta(days=9))
        current = WebsiteConnectionTarget.objects.create(connection=connection_row, target_key="articles", generation=2)
        # A reconnect left the old generation's verified target behind.
        self.assertFalse(cohorts.has_connected_website(self.org))
        current.verified_at = timezone.now()
        current.save()
        self.assertTrue(cohorts.has_connected_website(self.org))


class PrivateStrategyKeyTests(SimpleTestCase):
    KEYS = ("founder_journey", "founder_first_profile", "founder_posted_articles")

    def test_cf_strategy_sync_keeps_and_workers_never_see_founder_keys(self):
        existing = {"pillars": [{"slug": "old"}], **{key: {"kept": key} for key in self.KEYS}}
        incoming = {"pillars": [{"slug": "new"}], "founder_journey": {"cohort": "new_journey", "version": 1}}
        merged = editorial_catalog.merge_strategy(existing, incoming)
        self.assertEqual(merged["pillars"], [{"slug": "new"}])
        for key in self.KEYS:
            self.assertEqual(merged[key], {"kept": key})
        self.assertNotIn("founder_first_profile", editorial_catalog.merge_strategy({}, {"founder_first_profile": {"x": 1}}))
        public = editorial_catalog.public_strategy(merged)
        self.assertEqual(set(public), {"pillars"})

    def test_island_refresh_eligibility_ignores_founder_keys(self):
        config = OrganizationContentConfig(pillar_strategy={key: {"x": 1} for key in self.KEYS})
        self.assertFalse(island_refresh_scheduler._has_pillar_strategy(config))
        config.pillar_strategy = {**config.pillar_strategy, "other": 1}
        self.assertTrue(island_refresh_scheduler._has_pillar_strategy(config))


class SettingsTests(SimpleTestCase):
    def test_every_p1_setting_exists_with_its_documented_default(self):
        for name, default in P1_SETTING_DEFAULTS.items():
            with self.subTest(name=name):
                self.assertTrue(hasattr(settings, name), name)
                self.assertEqual(getattr(settings, name), default)
        self.assertEqual(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["community_chat_invite_resolve"], "30/minute")
        self.assertEqual(set(ALL_P1_FLAGS_ON) - set(P1_SETTING_DEFAULTS), set())

    def test_every_flag_defaults_off(self):
        self.assertFalse(cohorts.v2_enabled())
        self.assertFalse(cohorts.is_new_journey(Organization(pk=1, domain="saved.example.test")))
        self.assertIsNone(cohorts.public_payload(None))
        self.assertIsNone(cohorts.account_payload(None))


class ProductionShapeTests(TestCase):
    """The five startups from before, as the other tests build them."""

    def test_production_shapes(self):
        tala = make_named_legacy_org("talathrive")
        self.assertEqual(cohorts.read_marker(tala.organization)["cohort"], "legacy")
        self.assertIsNone(cohorts.read_marker(make_named_legacy_org(
            "talathrive", marker=False, domain="tala-no-marker.example.test").organization))
        self.assertTrue(cohorts.has_connected_website(tala.organization))
        self.assertTrue(all(run.run_request["delivery_mode"] == "review_draft" for run in tala.runs))
        la_vie = make_named_legacy_org("la_vie")
        self.assertEqual(la_vie.target.contract["mode"], "adopted_registry")
        self.assertIsNotNone(la_vie.target.verified_at)
        mlai = make_named_legacy_org("mlai")
        self.assertTrue(all(article.published_at for article in mlai.articles))
        from .billing import FREE_CONTENT_FACTORY_DOMAINS
        self.assertIn(mlai.organization.domain, FREE_CONTENT_FACTORY_DOMAINS)


@override_settings(**FLAGS)
class LockOrderTests(TestCase):
    """Every marker writer locks the Organization row before the config row.

    The Content Factory strategy sync and catalogue edits lock only the
    Organization row and then rewrite ``pillar_strategy``; a writer that
    locked only the config row could interleave with them and lose a key.
    """

    def _locks(self, call):
        calls = []
        org_lock, config_lock = Organization.objects.select_for_update, OrganizationContentConfig.objects.select_for_update

        def record(name, original):
            def wrapper(*args, **kwargs):
                calls.append(name)
                return original(*args, **kwargs)
            return wrapper

        with mock.patch.object(Organization.objects, "select_for_update", side_effect=record("organization", org_lock)), \
                mock.patch.object(OrganizationContentConfig.objects, "select_for_update",
                                  side_effect=record("config", config_lock)):
            call()
        return calls

    def assertOrganizationLockedFirst(self, calls):
        self.assertIn("config", calls)
        self.assertEqual(calls[0], "organization")
        for index, name in enumerate(calls):
            if name == "config":
                self.assertIn("organization", calls[:index])

    def test_update_marker(self):
        built = make_new_journey_org()
        calls = self._locks(lambda: cohorts.update_marker(built.organization, owner_click_required=True))
        self.assertOrganizationLockedFirst(calls)
        self.assertTrue(cohorts.read_marker(built.organization)["ownerClickRequired"])

    def test_mark_created(self):
        built = make_new_journey_org(marker=False)
        calls = self._locks(lambda: cohorts.mark_created(built.organization, company_id=built.company.pk))
        self.assertOrganizationLockedFirst(calls)
        self.assertEqual(cohorts.read_marker(built.organization)["assignedBy"], "create")
