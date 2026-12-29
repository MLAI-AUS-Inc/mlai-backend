"""Migration-backed integration suite. Run only under the repository's approved test database policy."""
from unittest.mock import patch

from django.test import TestCase, override_settings
from founder_tools.models import VibeRaisingCompany
from founder_tools.services import get_founder_company_context
from founder_tools.tests_company_create_idempotency import _Base, FLAGS_ON, NO_WEBSITE
from startup_updates.models import StartupProfile
from workflow_runs.models import ContentFactoryRun

from . import website_research as research
from . import website_research_jobs as jobs
from . import vibe_marketing_views as views
from .tests_startup_first_profile import AUTOFILL_URL
from .tests_website_review import EXAMPLE


@override_settings(**{**FLAGS_ON, "MY_STARTUP_WEBSITE_RESEARCH_ENABLED": True,
                      "MY_STARTUP_WEBSITE_PREFLIGHT_ENABLED": False, "MY_STARTUP_ONBOARDING_V3_ENABLED": True})
class ResearchIntegrationTests(_Base, TestCase):
    def setUp(self):
        super().setUp()
        wake = patch.object(jobs, "wake_after_commit")
        self.wake = wake.start()
        self.addCleanup(wake.stop)
        self.body = dict(firstProfile=True, createNew=True, domain="sunroom.example", publicUrl="https://sunroom.example/Shop/")

    def create(self, data=None):
        response = self.post(data or self.body, key="create-one")
        self.assertEqual(response.status_code, 201, response.data)
        return VibeRaisingCompany.objects.select_related("organization").get(pk=response.data["id"])

    def run_for(self, company, review):
        return ContentFactoryRun.objects.create(
            run_id="received", status="completed", workflow=jobs.ACTION, organization=company.organization,
            domain=review["domain"], result={"autofill": {"researchReview": EXAMPLE["read"]}},
            run_request=dict(research_version=1, client_request_id=jobs._key(review), site_revision=review["siteRevision"],
                             public_url=review["publicUrl"], company_id=str(company.pk),
                             organization_id=str(company.organization_id), research_depth="first_profile",
                             draft_mode=True, persist=False, roo_points_cost=0, roo_points_authorized=True))

    def test_creation_replay_and_changed_command(self):
        company = self.create()
        self.assertEqual(self.post(self.body, key="create-one").status_code, 200)
        self.assertEqual(self.post(dict(self.body, publicUrl="https://sunroom.example/Other"), key="create-one").status_code, 409)
        self.assertEqual(VibeRaisingCompany.objects.count(), 1)
        self.wake.assert_called_once_with(company.organization_id)
        self.assertEqual(research.current(company.organization)["publicUrl"], self.body["publicUrl"])

    def test_legacy_autofill_cannot_duplicate_or_overwrite_a_review(self):
        company = self.create()
        body = dict(companyId=str(company.pk), companyName=company.name, domain=company.domain)
        with patch.object(views, "_queue_content_factory_run") as dispatch:
            for request in (body, dict(body, researchDepth="first_profile")):
                response = self.client.post(AUTOFILL_URL, request, format="json")
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data["code"], "startup_research_in_progress")
            changed = dict(body, researchDepth="first_profile", publicUrl="https://sunroom.example/Other")
            response = self.client.post(AUTOFILL_URL, changed, format="json")
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data["code"], "site_changed")
            self.run_for(company, research.current(company.organization))
            jobs.process(company.organization_id)
            response = self.client.post(AUTOFILL_URL, body, format="json")
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data["code"], "open_website_research")
            dispatch.assert_not_called()

    def test_legacy_autofill_cannot_repoint_a_startup(self):
        with override_settings(MY_STARTUP_WEBSITE_RESEARCH_ENABLED=False):
            company = self.create(dict(firstProfile=True, createNew=True, domain=self.body["domain"]))
        body = dict(companyId=str(company.pk), companyName=company.name, domain="elsewhere.example",
                    confirmDomainChange=True)
        with patch.object(views, "_require_roo_points_for_ai_agent", return_value=(None, 100)):
            response = self.client.post(AUTOFILL_URL, body, format="json")
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "change_website_in_profile")
        company.refresh_from_db()
        self.assertEqual(company.domain, self.body["domain"])

    def test_stale_or_unavailable_free_ideas_never_charge_or_dispatch(self):
        company = self.create()
        context = get_founder_company_context(self.user, company.pk)
        revision = research.current(company.organization)["profileRevision"]

        def request(expected):
            return views.start_article_research(
                user=self.user, context=context, data={"expectedCostPoints": 0, "clientRequestId": "one-offer"},
                request_prefix="approved-ideas:", required_revision=expected)

        with (patch.object(views, "_queue_content_factory_run") as dispatch,
              patch.object(views, "charge_content_factory_topic_generation_for_user") as charge,
              patch("content_factory.first_article_entitlement.topic_batch_quote_free") as quote,
              patch("content_factory.first_article_entitlement.grant_topic_batch") as grant):
            for available, expected, code in ((False, revision, "offer_unavailable"),
                                              (True, revision, "review_required"),
                                              (True, revision + 1, "stale_save")):
                quote.return_value = available
                response = request(expected)
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data["code"], code)
            # A concurrent save can invalidate the review between quote and lock.
            with patch.object(research, "current", return_value={"acceptedProfileRevision": revision, "review": "saved"}):
                with patch.object(research, "snapshot", return_value={
                    "accepted_profile_revision": revision, "accepted_profile": {"public_url": self.body["publicUrl"]},
                }):
                    response = request(revision)
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data["code"], "stale_save")
            grant.assert_not_called()
            charge.assert_not_called()
            dispatch.assert_not_called()

    def test_no_site_then_attach(self):
        company = self.create(NO_WEBSITE)
        self.wake.assert_not_called()
        first = research.read(company, self.user).data
        self.assertEqual(first["phase"], "skipped")
        saved = self.post(dict(companyId=str(company.pk), name=company.name, domain=self.body["domain"],
                               publicUrl=self.body["publicUrl"], siteRevision=first["siteRevision"]))
        self.assertEqual(saved.status_code, 200, saved.data)
        self.wake.assert_called_once_with(company.organization_id)
        company.refresh_from_db()
        current = research.read(company, self.user).data
        self.assertEqual(current["siteRevision"], first["siteRevision"] + 1)
        self.assertEqual(current["savedValues"]["shortDescription"], NO_WEBSITE["shortDescription"])

    def test_late_delivery_cannot_change_a_corrected_startup(self):
        company = self.create()
        org = company.organization
        old = jobs._claim(org)
        run = self.run_for(company, old)
        corrected = self.post(dict(companyId=str(company.pk), name=company.name, domain="sunrooms.example",
                                   publicUrl="https://sunrooms.example/Shop/", siteRevision=old["siteRevision"]))
        self.assertEqual(corrected.status_code, 200, corrected.data)
        self.assertFalse(jobs._mutate(org, old, lambda r: jobs.finish(r, run)))
        company.refresh_from_db()
        self.assertEqual(org.pk, company.organization_id)
        current = research.read(company, self.user).data
        self.assertEqual(current["domain"], "sunrooms.example")
        self.assertNotEqual(current["lookupId"], old["lookupId"])
        self.assertEqual(current["suggestions"], [])

    def test_paid_history_stays_protected_even_after_confirmation(self):
        company = self.create()
        ContentFactoryRun.objects.create(run_id="paid", workflow="article_generation", status="completed",
                                         organization=company.organization, domain=company.domain)
        for domain in (company.domain, "elsewhere.example"):
            response = self.post(dict(companyId=str(company.pk), name=company.name, domain=domain,
                                      publicUrl=f"https://{domain}/different/", confirmDomainChange=True, siteRevision=1))
            self.assertEqual(response.status_code, 409)
        self.assertEqual(research.current(company.organization)["siteRevision"], 1)

    def test_completion_needs_explicit_review_and_saves_both_stores(self):
        company = self.create(dict(self.body, publicUrl=EXAMPLE["read"]["publicUrl"]))
        org = company.organization
        review = research.current(org)
        self.run_for(company, review)
        jobs.process(org.pk)
        company.refresh_from_db()
        response = research.read(company, self.user).data
        self.assertEqual(response["review"], "pending")
        self.assertFalse(company.organization.seed_keywords)
        self.assertFalse(ContentFactoryRun.objects.filter(workflow="auto_discovery").exists())
        body = dict(EXAMPLE["save"]["researchReview"], siteRevision=response["siteRevision"],
                    expectedProfileRevision=response["profileRevision"], lookupId=response["lookupId"],
                    reviewVersion=response["reviewVersion"])
        for _ in range(2):
            save = self.post(dict(companyId=str(company.pk), name=company.name, researchReview=body))
            self.assertEqual(save.status_code, 200, save.data)
        org.refresh_from_db()
        profile = StartupProfile.objects.get(organization=org)
        self.assertEqual(org.seed_keywords, EXAMPLE["afterSave"]["seedKeywords"])
        self.assertEqual(profile.positive_keywords, org.seed_keywords)
        self.assertEqual(org.competitors, ["citypots.example"])
        self.assertEqual(profile.competitor_domains, org.competitors)
        self.assertEqual(profile.target_audience, EXAMPLE["afterSave"]["targetAudience"])
        self.assertFalse(ContentFactoryRun.objects.filter(workflow="auto_discovery").exists())
        stale = self.post(dict(companyId=str(company.pk), name=company.name,
                               researchReview=dict(body, operationId="second-device")))
        self.assertEqual(stale.status_code, 409)
