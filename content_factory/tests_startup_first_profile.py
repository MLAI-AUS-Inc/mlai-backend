"""P1.5 and P1.6 (IF-P1-07): first-profile research that never comes back empty.

Gated by MY_STARTUP_ONE_FIELD_START_ENABLED and is_new_journey(org). Every
outbound call (CF dispatch, the homepage fetch, the topic batch) is mocked.
"""
from datetime import timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.response import Response
from rest_framework.test import APIClient

from content_factory import startup_first_profile as first_profile
from content_factory.first_article_entitlement import topic_batch_free
from content_factory.founder_journey_cohort import FIRST_PROFILE_KEY
from content_factory.founder_journey_testing import ALL_P1_FLAGS_ON, make_new_journey_org
from content_factory.island_research import refund_failed_topic_research
from content_factory.models import OrganizationContentConfig
from content_factory.vibe_marketing_views import _serialize_run
from content_factory.website_contract import WebsiteAuthorityError
from content_factory.website_models import WebsiteConnection
from founder_tools.models import VibeRaisingCompany
from founder_tools.profile_fields import company_avatar_url
from roo.models import Ledger
from startup_updates.models import StartupProfile
from tests.website_fixtures import CallbackFixtureClient
from website_adapter.models import WebsiteJob
from workflow_runs.models import ContentFactoryRun

AUTOFILL_URL = "/api/v1/vibe-marketing/autofill/"
VIEWS = "content_factory.vibe_marketing_views"
FETCH = "content_factory.website_live_fetch.fetch_live_route"
FLAGS = {**ALL_P1_FLAGS_ON, "ARTICLES_FREE_SETUP_RESEARCH_ENABLED": True}
WITHOUT_ONE_FIELD = {**FLAGS, "MY_STARTUP_ONE_FIELD_START_ENABLED": False}
WITHOUT_V2 = {**FLAGS, "MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED": False}
HOMEPAGE = b"""<html><head><title>Banksia Studio | Garden design in Melbourne</title>
<meta name="description" content="Native garden design for Melbourne homes.">
<meta property="og:site_name" content="Banksia Studio">
<meta property="og:image" content="/images/banksia-og.png">
<link rel="shortcut icon" href="https://banksia.studio/favicon.ico">
</head><body>Hi</body></html>"""
AUTOFILL = {
    "brandName": "Banksia Studio",
    "profileFields": {"shortDescription": "Banksia designs native gardens for Melbourne homes.",
                      "targetAudience": "Melbourne homeowners who want a native garden",
                      "problemSolved": "Gardens that need too much water."},
    "seedKeywords": ["native garden design", {"keyword": "drought tolerant plants"}],
    "researchQuality": {"status": "complete"},
    "siteProfile": {
        "platform": "Squarespace", "blogUrl": "https://banksia.studio/journal",
        "existingPosts": [{"url": "https://banksia.studio/journal/first", "title": "Our first garden"},
                          {"url": "http://banksia.studio/insecure", "title": "Dropped"}],
        "logoUrl": "https://banksia.studio/logo.png",
        "primaryCallToAction": {"label": "Book a consult", "url": "https://banksia.studio/book"},
        "homepage": {"title": "Banksia Studio", "description": "Native gardens."},
    },
}


class _Base:
    def setUp(self):
        patcher = patch("founder_tools.services.reconcile_user_slack_id_from_email")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.built = make_new_journey_org("banksia.studio")
        self.company = self.built.company
        self.org = self.built.organization
        self.client = APIClient()
        self.client.force_authenticate(user=self.built.owner)
        self.dispatched = []

    # -- helpers -------------------------------------------------------
    def fake_queue(self, *, endpoint, workflow, context, config, payload, **_kwargs):
        self.dispatched.append(dict(payload))
        return ContentFactoryRun.objects.create(
            run_id=f"autofill-{len(self.dispatched)}-{self.company.pk.hex[:6]}", workflow=workflow,
            domain=context.organization.domain, organization=context.organization, status="queued",
            run_request=dict(payload))

    def autofill(self, body=None, *, company=None, client=None, fetch=None):
        company = company or self.company
        payload = {"companyId": str(company.pk), "domain": company.domain, "draftOnly": True,
                   "draftMode": True, "researchDepth": "first_profile", **(body or {})}
        fetch = fetch if fetch is not None else patch(FETCH, return_value=(HOMEPAGE, {}))
        with patch(f"{VIEWS}._require_roo_points_for_ai_agent", return_value=(None, 100)), \
                patch(f"{VIEWS}._queue_content_factory_run", side_effect=self.fake_queue), fetch as fetcher:
            response = (client or self.client).post(AUTOFILL_URL, payload, format="json")
        return response, fetcher

    def state(self, org=None):
        config = OrganizationContentConfig.objects.get(organization=org or self.org)
        return (config.pillar_strategy or {}).get(FIRST_PROFILE_KEY) or {}

    def set_state(self, **values):
        config = OrganizationContentConfig.objects.get(organization=self.org)
        strategy = dict(config.pillar_strategy or {})
        strategy[FIRST_PROFILE_KEY] = {**first_profile._empty_state(), **strategy.get(FIRST_PROFILE_KEY, {}), **values}
        config.pillar_strategy = strategy
        config.save()

    def make_run(self, *, status="completed", result=None, run_id="fp-run-1", created_at=None):
        run = ContentFactoryRun.objects.create(
            run_id=run_id, workflow="startup_autofill", domain=self.org.domain, organization=self.org,
            status=status, run_request={"company_id": str(self.company.pk), "domain": self.org.domain,
                                        "research_depth": "first_profile", "client_request_id": "first-profile:x:1"},
            result=result if result is not None else {"autofill": AUTOFILL})
        if created_at is not None:
            ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=created_at)
            run.refresh_from_db()
        return run

    def apply(self, run, **kwargs):
        with patch(f"{VIEWS}.start_article_research",
                   return_value=Response({"runId": "topics-1"}, status=202)) as topics:
            result = first_profile.apply_first_profile(run, **kwargs)
        return result, topics


@override_settings(**FLAGS)
class FirstProfileAutofillRequestTests(_Base, TestCase):
    def test_cf_payload_is_budgeted_draft_mode_with_a_fresh_request_id_per_attempt(self):
        response, _ = self.autofill()
        self.assertEqual(response.status_code, 202, response.data)
        ContentFactoryRun.objects.filter(workflow="startup_autofill").update(status="completed")
        second, _ = self.autofill()
        self.assertEqual(second.status_code, 202, second.data)
        first_payload, second_payload = self.dispatched
        for payload in self.dispatched:
            self.assertEqual(payload["research_depth"], "first_profile")
            self.assertEqual(payload["budget_seconds"], 90)
            self.assertIs(payload["draft_mode"], True)
            self.assertTrue(payload["client_request_id"].startswith(f"first-profile:{self.company.pk}:"))
            self.assertNotIn("delivery_mode_confirmed", payload)
        self.assertNotEqual(first_payload["client_request_id"], second_payload["client_request_id"])

    def test_company_name_and_location_are_not_required_and_no_workspace_is_made(self):
        before = VibeRaisingCompany.objects.count()
        response, _ = self.autofill({"domain": ""})
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(VibeRaisingCompany.objects.count(), before)
        self.assertEqual(self.dispatched[0]["company_id"], str(self.company.pk))
        self.assertEqual(self.dispatched[0]["company_name"], self.company.name)

    def test_homepage_meta_is_stored_before_dispatch(self):
        response, fetcher = self.autofill()
        self.assertEqual(response.status_code, 202)
        fetcher.assert_called_once_with("https://banksia.studio/", "banksia.studio")
        state = self.state()
        self.assertEqual(state["homepageMeta"], {
            "title": "Banksia Studio | Garden design in Melbourne",
            "description": "Native garden design for Melbourne homes.",
            "ogSiteName": "Banksia Studio", "ogImage": "https://banksia.studio/images/banksia-og.png",
            "icon": "https://banksia.studio/favicon.ico"})
        self.assertEqual(state["runId"], response.data["runId"])

    def test_homepage_fetch_errors_are_swallowed(self):
        failing = patch(FETCH, side_effect=WebsiteAuthorityError("live_route_unavailable", "down"))
        response, _ = self.autofill(fetch=failing)
        self.assertEqual(response.status_code, 202, response.data)
        self.assertIsNone(self.state().get("homepageMeta"))
        self.assertEqual(len(self.dispatched), 1)

    def make_no_website(self):
        self.org.domain = f"startup-{self.company.pk}.invalid"
        self.org.save()
        VibeRaisingCompany.objects.filter(pk=self.company.pk).update(domain="")
        self.company.refresh_from_db()

    def test_a_no_website_org_is_refused_before_dispatch(self):
        self.make_no_website()
        for domain in ("", f"startup-{self.company.pk}.invalid"):
            with self.subTest(domain=domain):
                response, fetcher = self.autofill({"domain": domain})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.data, {"detail": "Add your website first.", "reason": "no_website"})
                self.assertEqual(self.dispatched, [])
                fetcher.assert_not_called()

    def test_a_no_website_org_that_brings_its_website_attaches_and_researches_it(self):
        # The legacy company-setup page posts the typed website for the active
        # company: that request runs today's attach-and-research path.
        self.make_no_website()
        body = {"companyId": str(self.company.pk), "companyName": "Banksia Studio",
                "domain": "https://banksia.studio/", "location": "Melbourne"}
        with patch(f"{VIEWS}._require_roo_points_for_ai_agent", return_value=(None, 100)), \
                patch(f"{VIEWS}._queue_content_factory_run", side_effect=self.fake_queue), \
                patch(FETCH, return_value=(HOMEPAGE, {})):
            response = self.client.post(AUTOFILL_URL, body, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(len(self.dispatched), 1)
        self.assertNotEqual(self.dispatched[0].get("research_depth"), "first_profile")
        self.company.refresh_from_db()
        self.assertEqual(self.company.domain, "banksia.studio")

    def test_the_no_website_refusal_needs_its_own_flag(self):
        self.make_no_website()
        with override_settings(MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED=False):
            response, fetcher = self.autofill({"domain": ""})
        # Today's 400 for a request with no website, not the new refusal.
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("reason", response.data)
        self.assertEqual(self.dispatched, [])
        fetcher.assert_not_called()

    def test_a_new_journey_draft_drops_an_unusable_linkedin(self):
        response, _ = self.autofill({"companyLinkedInUrl": "not a linkedin page"})
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(self.dispatched[-1]["existing_fields"]["companyLinkedInUrl"], "")
        self.assertEqual(self.dispatched[-1]["company_linkedin_url"], "")
        ContentFactoryRun.objects.filter(workflow="startup_autofill").update(status="completed")
        bare, _ = self.autofill({"companyLinkedInUrl": "linkedin.com/company/x"})
        self.assertEqual(bare.status_code, 202, bare.data)
        self.assertEqual(self.dispatched[-1]["existing_fields"]["companyLinkedInUrl"],
                         "https://www.linkedin.com/company/x")


class SwitchedOffAutofillRequestTests(_Base, TestCase):
    """researchDepth is ignored, and nothing new runs, with a flag off."""

    def assert_today(self, response, fetcher):
        self.assertEqual(response.status_code, 202, response.data)
        payload = self.dispatched[-1]
        self.assertEqual(payload["research_depth"], "deep")
        self.assertNotIn("budget_seconds", payload)
        fetcher.assert_not_called()

    def test_a_new_journey_org_with_a_switch_off(self):
        for label, flags in (("one-field off", WITHOUT_ONE_FIELD), ("V2 off", WITHOUT_V2)):
            with self.subTest(label), override_settings(**flags):
                ContentFactoryRun.objects.filter(workflow="startup_autofill").update(status="completed")
                self.assertEqual(self.autofill()[0].status_code, 400)  # today: a name is required
                response, fetcher = self.autofill({"companyName": self.company.name})
                self.assert_today(response, fetcher)
                self.assertEqual(self.state(), {})


@override_settings(**FLAGS)
class ApplyFirstProfileTests(_Base, TestCase):
    def test_fills_empty_fields_logo_seeds_and_site_profile(self):
        self.set_state(derivedName="New journey", runId="fp-run-1")
        config = OrganizationContentConfig.objects.get(organization=self.org)
        article_system, tech_stack = dict(config.article_system or {}), dict(config.tech_stack or {})
        result, _ = self.apply(self.make_run())
        self.assertEqual(result["status"], "applied", result)
        self.assertFalse(result["fallback"])
        self.company.refresh_from_db()
        self.org.refresh_from_db()
        self.assertEqual(self.company.name, "Banksia Studio")
        self.assertEqual(self.org.name, "Banksia Studio")
        profile = StartupProfile.objects.get(organization=self.org)
        self.assertEqual(profile.short_description, "Banksia designs native gardens for Melbourne homes.")
        self.assertEqual(profile.target_audience, "Melbourne homeowners who want a native garden")
        self.assertEqual(profile.problem_solved, "Gardens that need too much water.")
        self.assertEqual(company_avatar_url(self.company), "https://banksia.studio/logo.png")
        self.assertEqual(self.org.seed_keywords, ["native garden design", "drought tolerant plants"])
        state = self.state()
        self.assertEqual(state["siteProfile"]["platform"], "squarespace")
        self.assertEqual(state["siteProfile"]["blogUrl"], "https://banksia.studio/journal")
        self.assertEqual(state["siteProfile"]["existingPosts"],
                         [{"url": "https://banksia.studio/journal/first", "title": "Our first garden"}])
        self.assertEqual(state["siteProfile"]["primaryCallToAction"],
                         {"label": "Book a consult", "url": "https://banksia.studio/book"})
        self.assertEqual(state["appliedRunId"], "fp-run-1")
        config.refresh_from_db()
        self.assertEqual(config.article_system or {}, article_system)
        self.assertEqual(config.tech_stack or {}, tech_stack)

    def test_never_overwrites_what_the_founder_wrote(self):
        self.set_state(derivedName="Banksia", runId="fp-run-1")
        profile = StartupProfile.objects.get_or_create(organization=self.org)[0]
        profile.short_description = "My own words."
        profile.save()
        self.company.name = "Banksia Gardens Co"  # typed, not the derived name
        self.company.save()
        self.apply(self.make_run())
        self.company.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual(self.company.name, "Banksia Gardens Co")
        self.assertEqual(profile.short_description, "My own words.")
        self.assertEqual(profile.target_audience, "Melbourne homeowners who want a native garden")

    def test_runs_once_per_org_and_the_sweep_does_nothing_after(self):
        self.set_state(runId="fp-run-1")
        run = self.make_run()
        first, topics = self.apply(run)
        self.assertEqual(first["status"], "applied")
        self.assertEqual(topics.call_count, 1)
        again, topics_again = self.apply(run)
        self.assertEqual(again["status"], "already_applied")
        topics_again.assert_not_called()
        with patch(f"{VIEWS}.start_article_research") as swept_topics:
            self.assertEqual(first_profile.sweep()["applied"], 0)
        swept_topics.assert_not_called()

    def test_homepage_fallback_fills_name_and_one_liner_when_research_fails(self):
        self.set_state(derivedName="New journey", runId="fp-run-1", homepageMeta={
            "title": "Banksia Studio | Garden design", "description": "Native garden design for Melbourne homes.",
            "ogSiteName": None, "ogImage": "https://banksia.studio/og.png", "icon": None})
        result, _ = self.apply(self.make_run(status="failed", result={"error": "Research could not finish."}))
        self.assertEqual(result["status"], "applied")
        self.assertTrue(result["fallback"])
        self.company.refresh_from_db()
        self.assertEqual(self.company.name, "Banksia Studio")
        self.assertEqual(StartupProfile.objects.get(organization=self.org).short_description,
                         "Native garden design for Melbourne homes.")
        self.assertEqual(company_avatar_url(self.company), "https://banksia.studio/og.png")

    def test_a_fallback_result_without_a_one_liner_uses_the_homepage(self):
        self.set_state(runId="fp-run-1", homepageMeta={"title": "Banksia", "description": "Gardens that thrive.",
                                                       "ogSiteName": None, "ogImage": None, "icon": None})
        self.apply(self.make_run(result={"autofill": {"researchQuality": {"status": "fallback", "partial": True},
                                                 "profileFields": {"targetAudience": "Gardeners"}}}))
        self.assertEqual(StartupProfile.objects.get(organization=self.org).short_description, "Gardens that thrive.")

    def test_one_retry_for_a_transient_failure_outside_the_free_setup_cap(self):
        self.set_state(runId="fp-run-1", homepageMeta={"title": "Banksia Studio", "description": "Native gardens.",
                                                       "ogSiteName": None, "ogImage": None, "icon": None})
        failed = self.make_run(status="failed", result={"error": "Model busy", "retryable": True})
        with patch(f"{VIEWS}._queue_content_factory_run", side_effect=self.fake_queue), \
                patch("content_factory.billing.record_free_setup_use") as recorded:
            result, topics = self.apply(failed)
        self.assertEqual(result["status"], "retried")
        recorded.assert_not_called()
        topics.assert_not_called()
        [retry_payload] = self.dispatched
        self.assertNotEqual(retry_payload["client_request_id"], failed.run_request["client_request_id"])
        state = self.state()
        self.assertEqual(state["retryCount"], 1)
        self.assertEqual(state["runId"], result["runId"])
        self.assertIsNone(state["appliedRunId"])
        # The founder already sees a name and a one-liner while the retry runs.
        self.assertEqual(StartupProfile.objects.get(organization=self.org).short_description, "Native gardens.")
        # The retry's result may replace what the homepage filled.
        retry = ContentFactoryRun.objects.get(run_id=result["runId"])
        retry.status, retry.result = "completed", {"autofill": AUTOFILL}
        retry.save()
        final, _ = self.apply(retry)
        self.assertEqual(final["status"], "applied")
        self.assertEqual(StartupProfile.objects.get(organization=self.org).short_description,
                         "Banksia designs native gardens for Melbourne homes.")

    def test_never_more_than_one_retry(self):
        self.set_state(runId="fp-run-2", retryCount=1)
        with patch(f"{VIEWS}._queue_content_factory_run", side_effect=self.fake_queue):
            result, _ = self.apply(self.make_run(status="failed", run_id="fp-run-2",
                                            result={"error": "Model busy", "retryable": True}))
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.dispatched, [])

    def test_a_draft_audience_is_seeded_without_activation_or_an_offer(self):
        self.set_state(runId="fp-run-1")
        result, _ = self.apply(self.make_run())
        config = OrganizationContentConfig.objects.get(organization=self.org)
        catalog = config.pillar_strategy["editorial_catalog"]
        [audience] = catalog["audience_options"]
        self.assertEqual(audience["status"], "draft")
        self.assertIsNone(audience["approved_by"])
        self.assertTrue(audience["allow_no_offer"])
        self.assertEqual(audience["description"], "Melbourne homeowners who want a native garden")
        self.assertEqual(catalog.get("cta_options", []), [])
        self.assertEqual(catalog["approval_receipts"].get("audience", {}), {})
        self.assertEqual(result["audienceId"], audience["id"])
        self.assertEqual(self.state()["draftAudienceId"], audience["id"])

    def test_the_free_topic_batch_starts_once_and_never_at_a_price(self):
        self.set_state(runId="fp-run-1")
        result, topics = self.apply(self.make_run())
        topics.assert_called_once()
        data = topics.call_args.kwargs["data"]
        self.assertEqual(data["expectedCostPoints"], 0)
        self.assertEqual(data["requestedTopicCount"], 4)
        self.assertEqual(result["topicBatchRunId"], "topics-1")
        self.assertEqual(self.state()["topicBatchRunId"], "topics-1")

    @override_settings(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=False)
    def test_no_topic_batch_without_free_setup_research(self):
        self.set_state(runId="fp-run-1")
        result, topics = self.apply(self.make_run())
        topics.assert_not_called()
        self.assertIsNone(result["topicBatchRunId"])

    def test_every_new_org_ends_up_with_seed_keywords(self):
        self.set_state(runId="fp-run-1")
        self.apply(self.make_run(status="failed", result={}))
        self.org.refresh_from_db()
        self.assertTrue(self.org.seed_keywords)
        self.assertTrue(all(isinstance(item, str) and item for item in self.org.seed_keywords))

    def test_a_pending_or_superseded_run_does_nothing(self):
        self.set_state(runId="fp-run-1")
        self.assertEqual(self.apply(self.make_run(status="running"))[0]["status"], "pending")
        self.set_state(runId="another-run")
        self.assertEqual(self.apply(self.make_run(run_id="fp-run-3"))[0]["status"], "superseded")


@override_settings(**FLAGS)
class PollAndSweepTests(_Base, TestCase):
    def test_the_run_poll_applies_a_terminal_first_profile_run(self):
        self.set_state(runId="fp-run-1")
        run = self.make_run()
        with patch(f"{VIEWS}._call_content_factory_run_status", return_value={}), \
                patch(f"{VIEWS}.start_article_research", return_value=Response({"runId": "t"}, status=202)):
            response = self.client.get(f"/api/v1/vibe-marketing/runs/{run.run_id}/",
                                       {"company_id": str(self.company.pk), "view": "status"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.state()["appliedRunId"], run.run_id)

    def test_the_sweep_syncs_a_running_run_and_applies_it(self):
        run = self.make_run(status="running", result={})
        self.set_state(runId=run.run_id, startedAt=timezone.now().isoformat())
        remote = {"run_id": run.run_id, "workflow": "startup_autofill", "status": "completed",
                  "result": {"status": "completed", "autofill": AUTOFILL}}
        with patch(f"{VIEWS}._call_content_factory_run_status", return_value=remote), \
                patch(f"{VIEWS}.start_article_research", return_value=Response({"runId": "t"}, status=202)):
            summary = first_profile.sweep()
        self.assertEqual(summary["applied"], 1, summary)
        self.assertEqual(StartupProfile.objects.get(organization=self.org).target_audience,
                         "Melbourne homeowners who want a native garden")

    def test_the_sweep_finishes_a_stuck_run_with_the_fallback(self):
        long_ago = timezone.now() - timedelta(minutes=20)
        run = self.make_run(status="running", result={}, created_at=long_ago)
        self.set_state(runId=run.run_id, startedAt=long_ago.isoformat(),
                       homepageMeta={"title": "Banksia Studio", "description": "Native gardens.",
                                     "ogSiteName": None, "ogImage": None, "icon": None})
        with patch(f"{VIEWS}._call_content_factory_run_status", return_value={}), \
                patch(f"{VIEWS}.start_article_research", return_value=Response({"runId": "t"}, status=202)):
            summary = first_profile.sweep()
        self.assertEqual(summary["applied"], 1, summary)
        self.assertEqual(StartupProfile.objects.get(organization=self.org).short_description, "Native gardens.")

    def test_the_sweep_never_reads_configs_outside_its_window(self):
        run = self.make_run(status="completed")
        self.set_state(runId=run.run_id, startedAt=timezone.now().isoformat())
        OrganizationContentConfig.objects.filter(organization=self.org).update(
            updated_at=timezone.now() - timedelta(hours=25))
        with patch.object(first_profile, "read_state", wraps=first_profile.read_state) as read:
            summary = first_profile.sweep()
        self.assertEqual(summary["checked"], 0, summary)
        read.assert_not_called()
        self.assertIsNone(self.state().get("appliedRunId"))

    def test_the_sweep_scan_is_bounded(self):
        self.set_state(appliedRunId="done", runId="done")
        with patch.object(first_profile, "SWEEP_SCAN_LIMIT", 0), \
                patch.object(first_profile, "read_state", wraps=first_profile.read_state) as read:
            first_profile.sweep()
        read.assert_not_called()

    def test_the_founder_journey_runner_finds_the_sweep(self):
        from content_factory.founder_journey_sweeps import run_founder_journey_sweeps
        result = run_founder_journey_sweeps(sweeps=("content_factory.startup_first_profile:sweep",))
        self.assertEqual(result["sweeps"]["content_factory.startup_first_profile:sweep"], "completed")


@override_settings(**FLAGS, ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
class ConnectedStartupTests(_Base, TestCase):
    """A startup from before there was a first profile, that connects its website now."""

    def setUp(self):
        super().setUp()
        self.connection = WebsiteConnection.objects.create(
            organization=self.org, authorized_by=self.built.owner, repository_id=42, github_repo="ada/site", installation_id="123",
            branch="main")
        StartupProfile.objects.update_or_create(
            organization=self.org, defaults={"short_description": "Native garden design for Melbourne homes"})

    def connect(self, *, state="working", ago=timedelta(0), **values):
        job = WebsiteJob.objects.create(connection=self.connection, kind=values.pop("kind", "connect"), state=state, **values)
        WebsiteJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - ago)
        return job

    def tick(self, status=202):
        answer = {"runId": "topics-1"} if status < 300 else {"detail": "Not now."}
        with patch(f"{VIEWS}.start_article_research", return_value=Response(answer, status=status)) as topics:
            started = first_profile.sweep()["topics"]
        return started, topics

    def test_its_free_topic_research_starts_once_with_the_work_on_the_website(self):
        self.connect()
        started, topics = self.tick()
        self.assertEqual(started, 1)
        self.assertEqual(topics.call_args.kwargs["data"], {
            "requestedTopicCount": 4, "expectedCostPoints": 0, "clientRequestId": f"first-profile-topics:{self.company.pk}"})
        self.assertEqual(self.state()["topicBatchRunId"], "topics-1")
        self.org.refresh_from_db()
        self.assertEqual(self.org.seed_keywords[0], "native garden design")  # Something to look for.
        self.assertEqual(self.tick()[1].call_count, 0)

    def test_a_refused_start_is_not_tried_every_minute(self):
        self.connect()
        self.assertEqual(self.tick(status=409)[0], 0)
        self.assertEqual(self.tick()[1].call_count, 0)

    def test_nobody_else_gets_one(self):
        topic = {"id": "topic:1", "title": "Native plants for shade", "source": "research"}
        cases = {
            "the website was connected a while ago": lambda: self.connect(state="done", ago=timedelta(hours=2)),
            "the founder stopped it": lambda: self.connect(state="cancelled"),
            "another kind of work": lambda: self.connect(kind="publish"),
            "its first profile is on its way and starts it": lambda: (self.connect(), self.set_state(runId="fp-run-1")),
            "it had one": lambda: (self.connect(), self.set_state(topicBatchAttemptedAt="2026-12-24T00:00:00+00:00")),
        }
        for name, prepare in cases.items():
            with self.subTest(name), transaction.atomic():
                prepare()
                started, topics = self.tick()
                topics.assert_not_called()
                self.assertEqual(started, 0)
                transaction.set_rollback(True)
        self.connect()
        for name, target, value in (
            ("it has researched topics", "content_factory.content_first_article.research_topics", [topic]),
            ("its free research is used", "content_factory.first_article_entitlement.topic_batch_quote_free", False),
            ("it has no website", f"{first_profile.__name__}.organization_has_website", False),
        ):
            with self.subTest(name), patch(target, return_value=value):
                self.assertEqual(self.tick()[1].call_count, 0)
        with self.subTest("the switch is off"), override_settings(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=False):
            self.assertEqual(self.tick()[1].call_count, 0)
        with self.subTest("nobody has said what it does"):
            StartupProfile.objects.filter(organization=self.org).update(short_description="")
            OrganizationContentConfig.objects.filter(organization=self.org).update(brand_name="", company_context="")
            type(self.org).objects.filter(pk=self.org.pk).update(name=self.org.domain, seed_keywords=[])
            self.assertEqual(self.tick()[1].call_count, 0)

    def test_one_startup_never_holds_up_the_next(self):
        other = make_new_journey_org("second.studio")
        connection = WebsiteConnection.objects.create(
            organization=other.organization, authorized_by=other.owner, repository_id=43, github_repo="ada/second", installation_id="123",
            branch="main")
        StartupProfile.objects.update_or_create(
            organization=other.organization, defaults={"short_description": "Second hand bikes for students"})
        self.connect()
        WebsiteJob.objects.create(connection=connection, kind="connect")
        from content_factory import seed_backfill
        apply_plan = seed_backfill.apply_plan
        with patch.object(seed_backfill, "apply_plan", side_effect=[RuntimeError("the first one"), apply_plan]), \
                self.assertLogs(first_profile.logger, "WARNING"):
            started, topics = self.tick()
        self.assertEqual(started, 1)
        self.assertEqual(topics.call_args.kwargs["data"]["clientRequestId"], f"first-profile-topics:{other.company.pk}")


@override_settings(**FLAGS, ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
class TopicsAgainTests(_Base, TestCase):
    """First topics that our search service refused. No founder pressed for them, so the server asks again by itself."""

    def setUp(self):
        super().setUp()
        with patch(f"{VIEWS}._queue_content_factory_run", side_effect=self.fake_queue):
            first_profile._first_topics(self.company, self.org)
        self.began = parse_datetime(self.state()["topicBatchAttemptedAt"])

    def stop(self, code="DATAFORSEO_UNAVAILABLE", *, status="failed", **result):
        """The worker reports how the latest research ended, and the free batch goes back."""
        run = ContentFactoryRun.objects.filter(organization=self.org, workflow="auto_discovery").latest("pk")
        run.status, run.result = status, {"error_code": code, "retryable": False, **result}
        run.save()
        refund_failed_topic_research(run)
        return run

    def tick(self, **after):
        with patch(f"{VIEWS}._queue_content_factory_run", side_effect=self.fake_queue):
            return first_profile.sweep(now=self.began + timedelta(**after))["topicsAgain"]

    def grants(self):
        return sorted(key.rsplit(f"org:{self.org.pk}:")[-1] for key in Ledger.objects.filter(
            reference_type="FIRST_ARTICLE_FREE").values_list("idempotency_key", flat=True))

    def test_it_is_asked_again_on_the_same_free_batch(self):
        first = self.stop()
        self.assertEqual(self.tick(minutes=59), 0)
        self.assertEqual(self.tick(hours=1), 1)
        before, again = self.dispatched
        for key in ("domain", "slack_user_id", "requested_topic_count", "roo_points_billing_status", "roo_points_ledger_id",
                    "roo_points_entitlement", "roo_points_action", "roo_points_cost"):
            self.assertEqual(again[key], before[key], key)
        self.assertEqual((again["roo_points_billing_status"], again["roo_points_cost"]), ("entitled", 0))
        self.assertNotEqual(again["client_request_id"], before["client_request_id"])
        self.assertLessEqual(len(again["client_request_id"]), 100)
        self.assertNotEqual(self.state()["topicBatchRunId"], first.run_id)
        self.assertEqual(self.tick(hours=1, minutes=1), 0)                    # It is at work.
        self.stop()
        self.assertEqual(self.grants(), ["topics", "topics:released"])
        self.assertTrue(topic_batch_free(self.org, self.built.owner))         # The founder's own free one.

    def test_each_wait_is_as_long_as_all_the_tries_before_it(self):
        tries = []
        self.stop()
        for hour in range(24 * 9):
            if self.tick(hours=hour):
                tries.append(hour)
                self.stop()
        self.assertEqual(tries, [1, 2, 4, 8, 16, 32, 64, 128])

    @override_settings(ROO_API_KEY="synthetic-test-key", INTERNAL_API_KEY="synthetic-test-key")
    def test_nobody_is_told_that_it_failed(self):
        self.stop()
        self.tick(hours=1)
        self.stop()
        runs = ContentFactoryRun.objects.filter(workflow="auto_discovery", status="failed")
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertNotIn("startedByFounder", _serialize_run(run, mode="summary"))
            with patch("integrations.services.slack.SlackService.send_dm") as message:
                response = CallbackFixtureClient().post("/api/content-factory/callback", {
                    "event_type": "generation_failed", "run_id": run.run_id, "job_id": run.run_id, "workflow": "auto_discovery",
                    "domain": self.org.domain, "slack_user_id": "U123", "error_code": "DATAFORSEO_UNAVAILABLE",
                    "error": "40200 Payment Required."}, format="json", HTTP_X_API_KEY="synthetic-test-key")
            self.assertEqual(response.status_code, 200, response.content)
            message.assert_not_called()

    def test_a_worker_that_was_down_is_asked_again(self):
        self.stop(status="blocked", code="", retryable=True)
        self.assertEqual(self.tick(hours=1), 1)

    def test_the_run_of_a_start_that_the_worker_did_not_take_is_kept(self):
        with patch(f"{VIEWS}.start_article_research", return_value=Response({"runId": "down-1", "status": "blocked"}, status=503)):
            self.assertEqual(first_profile.start_topic_batch(self.company), "down-1")

    def test_nobody_else_gets_another_one(self):
        topic = {"id": "topic:1", "title": "Native plants for shade", "source": "research"}
        own = {"workflow": "auto_discovery", "domain": self.org.domain, "organization": self.org}
        cases = {
            "it found topics": lambda: self.stop("", status="awaiting_confirmation"),
            "it is at work": lambda: None,
            "the research itself found nothing": lambda: self.stop("NO_OPPORTUNITIES"),
            "the founder's own research is at work": lambda: (
                self.stop(), ContentFactoryRun.objects.create(run_id="own", status="running", **own)),
            "the startup is closed": lambda: (
                self.stop(), VibeRaisingCompany.objects.filter(pk=self.company.pk).update(closed_at=timezone.now())),
        }
        for name, prepare in cases.items():
            with self.subTest(name), transaction.atomic():
                prepare()
                self.assertEqual(self.tick(hours=1), 0)
                transaction.set_rollback(True)
        for name, target, value in (
            ("the founder has topics", "content_factory.content_first_article.research_topics", [topic]),
            ("research is paused", "content_factory.research_workspace.research_paused", True),
            ("it has no website any more", f"{first_profile.__name__}.organization_has_website", False),
        ):
            with self.subTest(name), transaction.atomic(), patch(target, return_value=value):
                self.stop()
                self.assertEqual(self.tick(hours=1), 0)
                transaction.set_rollback(True)
        self.stop()
        with self.subTest("the switch is off"), override_settings(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=False):
            self.assertEqual(self.tick(hours=1), 0)
        self.assertEqual(len(self.dispatched), 1)

    def test_two_sweeps_at_once_ask_once(self):
        seen = self.state()
        self.assertTrue(first_profile._claim_topics_again(self.org, seen, timezone.now()))
        self.assertFalse(first_profile._claim_topics_again(self.org, seen, timezone.now()))

    def test_a_minute_has_time_for_a_few_and_one_never_holds_up_the_next(self):
        other = make_new_journey_org("second.studio")
        with patch(f"{VIEWS}._queue_content_factory_run", side_effect=self.fake_queue):
            first_profile._first_topics(other.company, other.organization)
        ContentFactoryRun.objects.filter(workflow="auto_discovery").update(
            status="failed", result={"error_code": "DATAFORSEO_UNAVAILABLE"})
        with patch.object(first_profile, "TOPICS_AGAIN_LIMIT", 1):
            self.assertEqual([self.tick(hours=2, minutes=minute) for minute in range(3)], [1, 1, 0])
        self.assertEqual({order["domain"] for order in self.dispatched[2:]}, {"banksia.studio", "second.studio"})
        ContentFactoryRun.objects.filter(workflow="auto_discovery").update(
            status="failed", result={"error_code": "DATAFORSEO_UNAVAILABLE"})
        repeat = first_profile._repeat_topic_batch
        with patch.object(first_profile, "_repeat_topic_batch", side_effect=[RuntimeError("the first one"), repeat(other.company)]), \
                self.assertLogs(first_profile.logger, "WARNING"):
            self.assertEqual(self.tick(hours=5), 1)


class GateTests(_Base, TestCase):
    def test_disabled_without_the_flag_and_skipped_without_the_founder_journey(self):
        self.set_state(runId="fp-run-1")
        run = self.make_run()
        with override_settings(**WITHOUT_ONE_FIELD):
            self.assertEqual(first_profile.apply_first_profile(run)["status"], "disabled")
            self.assertEqual(first_profile.sweep(), {"status": "disabled"})
        with override_settings(**WITHOUT_V2):
            self.assertEqual(first_profile.apply_first_profile(run)["status"], "skipped")
        self.assertEqual(self.state().get("appliedRunId"), None)


class PureHelperTests(TestCase):
    def test_parse_homepage_meta(self):
        meta = first_profile.parse_homepage_meta(HOMEPAGE, "banksia.studio")
        self.assertEqual(meta["ogImage"], "https://banksia.studio/images/banksia-og.png")
        self.assertIsNone(first_profile.parse_homepage_meta(b"<html><body>none</body></html>", "x.test"))
        unsafe = first_profile.parse_homepage_meta(
            b'<meta property="og:image" content="javascript:alert(1)"><title>T</title>', "x.test")
        self.assertIsNone(unsafe["ogImage"])

    def test_site_profile_is_bounded(self):
        profile = first_profile.site_profile_from_autofill({"siteProfile": {
            "platform": "MySpace", "existingPosts": [{"url": f"https://x.test/{i}", "title": "t"} for i in range(80)],
            "primaryCallToAction": {"label": "Go", "url": "http://x.test"}}})
        self.assertEqual(profile["platform"], "unknown")
        self.assertEqual(len(profile["existingPosts"]), 50)
        self.assertIsNone(profile["primaryCallToAction"])
        self.assertIsNone(first_profile.site_profile_from_autofill({}))

    def test_fallback_seed_keywords(self):
        seeds = first_profile.fallback_seed_keywords
        self.assertEqual(seeds(name="Ledger Mates", description="Bookkeeping for tradies", audience="Tradies"),
                         ["bookkeeping", "bookkeeping for tradies"])
        self.assertEqual(seeds(name="Ledger Mates", description="We are passionate about books", audience="Tradies"),
                         ["passionate about", "about books", "tradies"])                  # Two by two, as before.
        self.assertEqual(seeds(name="Ledger Mates"), ["ledger mates"])
        self.assertEqual(seeds(domain="banksia.studio"), ["banksia"])

    def test_homepage_meta_gives_up_after_the_budget(self):
        import time

        def slow(*_args, **_kwargs):
            time.sleep(0.3)
            return HOMEPAGE, {}
        with patch(FETCH, side_effect=slow), patch.object(first_profile, "HOMEPAGE_FETCH_SECONDS", 0.05):
            self.assertIsNone(first_profile.homepage_meta("banksia.studio"))
        self.assertIsNone(first_profile.homepage_meta("startup-1.invalid"))
