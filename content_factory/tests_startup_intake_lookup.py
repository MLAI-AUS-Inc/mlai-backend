"""Exercise the Chat facade with real persisted company, review and run records."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from founder_tools.tests_startup_intake import FLAGS, MANUAL, ROOT, SITE, IntakeCases
from founder_tools.models import VibeRaisingCompany
from roo.models import Ledger
from startup_updates.models import StartupProfile
from website_adapter.models import WebsiteJob
from workflow_runs.models import ContentFactoryRun

from . import billing, startup_first_profile as first, startup_intake_lookup as jobs, startup_onboarding
from . import vibe_marketing_views as views
from .models import OrganizationContentConfig

REVIEW = ROOT + "vibe-marketing/autofill/"
ENABLED = {**FLAGS, "ARTICLES_FREE_SETUP_RESEARCH_ENABLED": True, "ARTICLES_FREE_SETUP_AUTOFILL_DAILY_CAP": 1}
RESULT = {
    "brandName": "Banksia Studio",
    "profileFields": {"shortDescription": "Gardens for schools.", "targetAudience": "Schools",
                      "problemSolved": "Saving water"},
    "siteProfile": {"homepage": {"description": "Gardens for schools.", "title": "Our garden"}},
    "companyContext": "Working with teachers.", "competitorDomains": ["neighbour.au"],
    "seedKeywords": ["native garden"], "researchQuality": {"status": "complete"},
    "sources": [{"url": "https://www.banksia.studio/Project/about?ref=remove"},
                {"url": "https://banksia.studio/Other"}, {"url": "https://127.0.0.1/Project"}],
}


class ProjectionTests(SimpleTestCase):
    def test_evidence_and_inferred_words_are_distinct_and_project_scoped(self):
        choices = jobs.proposals(RESULT, "https://banksia.studio/Project")
        self.assertEqual(choices["origins"]["shortDescription"], "website")
        self.assertEqual(choices["origins"]["seedKeywords"], "suggested")
        self.assertEqual(choices["origins"]["name"], "suggested")
        self.assertEqual([s["url"] for s in choices["sources"]], ["https://www.banksia.studio/Project/about"])

    def test_connection_and_hourly_sweep_cannot_order_topics_for_intake(self):
        self.assertFalse(first._topics_due({"intakeVersion": 1, "topicBatchAttemptedAt": "never"}, timezone.now()))

    def test_malformed_result_optional_collections_do_not_create_entries(self):
        review = jobs.proposals({"sources": 22, "competitors": "guesses"}, "https://banksia.studio")
        self.assertFalse(review["sources"] or review["suggestions"])

    def test_an_overview_does_not_accept_the_marketing_brief_or_dismissed_competitors(self):
        text = ("## Positioning\nSchool gardens.\n\n## Proof\nCompetitors include other.au.\n"
                "## Tone\nReview these notes before publishing.")
        review = jobs.proposals({"companyContext": text}, "https://banksia.studio")
        self.assertEqual(review["suggestions"], {"companyContext": "School gardens."})
        self.assertFalse(jobs._overview("## Positioning\nSite. Review this profile before publishing."))
        self.assertEqual(jobs._overview("Plain text about us."), "Plain text about us.")


class LookupScenarios(IntakeCases):
    """Public API scenarios shared by local model-only probes and the CI database."""
    def setUp(self):
        super().setUp()
        for name, kwargs in (("_roo_points_balance_for_user", {"return_value": 0}),
                             ("_queue_content_factory_run", {"side_effect": self._queue}),
                             ("_call_content_factory_run_status", {"return_value": {}})):
            control = patch.object(views, name, **kwargs)
            control.start()
            self.addCleanup(control.stop)
        self.sent = []

    def _queue(self, *, workflow, context, payload, **kwargs):
        self.assertEqual(workflow, "startup_autofill")
        self.assertEqual(payload["roo_points_cost"], 0)
        self.assertFalse(payload["persist"])
        self.assertNotIn("abn", payload)
        self.sent.append(payload)
        return ContentFactoryRun.objects.create(run_id=str(uuid4()), workflow=workflow, status="queued",
            organization=context.organization, domain=context.organization.domain, run_request=payload)

    def finish(self, run, result=RESULT):
        run.result = {"autofill": result}
        run.status = "completed"
        run.save()
        return first.apply_first_profile(run)["status"]

    def test_lost_wake_and_legacy_request_share_one_admission(self):
        company = self.company()
        initial = self.read(company)
        self.assertEqual(initial["state"], "pending")
        self.assertFalse(self.sent)
        args = dict(companyId=str(company.pk), draftOnly=True, draftMode=True,
                    domain=company.domain, researchDepth="first_profile")
        self.assertEqual(self.client.post(REVIEW, args, format="json").status_code, 409)
        with override_settings(MY_STARTUP_ONE_FIELD_START_ENABLED=False):
            self.assertEqual(self.client.post(REVIEW, args, format="json").status_code, 409)
        config = OrganizationContentConfig.objects.get(organization=company.organization)
        self.assertEqual(startup_onboarding.read_status(config, True), "running")
        jobs.sweep(timezone.now())
        jobs.dispatch(company.pk, initial["lookupId"])
        self.assertEqual(self.client.post(REVIEW, args, format="json").status_code, 202)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["public_url"], "https://www.banksia.studio/Project")
        self.assertEqual(self.read(company)["state"], "running")
        run = ContentFactoryRun.objects.get()
        self.assertEqual(self.finish(run), "applied")
        self.assertEqual(self.finish(run), "already_applied")
        config.refresh_from_db()
        self.assertEqual(startup_onboarding.read_status(config, True), "done")
        self.assertFalse(views._latest_runs_for_org(company.organization))
        self.assertEqual(self.read(company)["profileRevision"], initial["profileRevision"])
        self.assertEqual(len(billing._free_setup_uses(self.owner, jobs.ACTION, None)[3]), 1)
        self.assertFalse(WebsiteJob.objects.exists() or Ledger.objects.exists())

    def test_reconcile_an_accepted_job_after_failure_to_record_its_id(self):
        company = self.company()
        now = timezone.now()
        with patch.object(jobs, "_change", side_effect=RuntimeError("lost after remote acceptance")):
            with self.assertRaises(RuntimeError):
                jobs.dispatch(company.pk, self.read(company)["lookupId"], now=now)
        jobs.sweep(now + timedelta(minutes=3))
        self.assertEqual(self.read(company)["state"], "running")
        self.assertEqual(len(self.sent), 1)

    def test_retry_keeps_free_use_and_retires_previous_callback(self):
        company = self.company()
        jobs.sweep(timezone.now())
        old = ContentFactoryRun.objects.get()
        old.status, old.result = "failed", {"retryable": True}
        old.save()
        self.assertEqual(first.apply_first_profile(old)["status"], "retried")
        jobs.sweep(timezone.now())
        self.assertEqual(len(self.sent), 2)
        self.assertNotEqual(self.sent[0]["client_request_id"], self.sent[1]["client_request_id"])
        self.assertEqual(self.finish(old), "superseded")
        self.assertEqual(len(billing._free_setup_uses(self.owner, jobs.ACTION, None)[3]), 1)
        self.finish(ContentFactoryRun.objects.exclude(pk=old.pk).get(), {"researchQuality": {"status": "fallback"},
                                                                       "brandName": "A fallback"})
        self.assertEqual(self.read(company)["state"], "partial")

    def test_reject_and_accept_are_sparse_and_no_automatic_topic_grant(self):
        company = self.company()
        jobs.sweep(timezone.now())
        run = ContentFactoryRun.objects.get()
        self.finish(run)
        row = self.read(company)
        self.assertFalse(row["fields"]["competitors"] or row["fields"]["shortDescription"])
        body = self.edit(company, confirmProfile=True, shortDescription="We teach gardening.", seedKeywords=["native garden"],
                         researchReview={"lookupId": row["lookupId"], "acceptedFields": ["seedKeywords"],
                                         "dismissedFields": ["competitors"]})
        self.post(body, "save", 200)
        self.post(body, "save", 200)
        self.assertEqual(self.post({**body, "name": "Another"}, "save", 409)["reason"], "idempotency_conflict")
        self.assertEqual(self.post(body, "other-device", 409)["reason"], "stale_profile")
        saved = self.read(company)
        self.assertTrue(saved["confirmed"])
        self.assertFalse(saved["exempt"])
        self.assertNotIn("competitors", saved["researchReview"]["suggestions"])
        self.assertEqual(saved["researchReview"]["origins"]["seedKeywords"], "suggested")
        company.refresh_from_db()
        self.assertEqual(company.organization.seed_keywords, ["native garden"])
        self.assertFalse(company.organization.competitors)
        self.assertEqual(company.organization.startup_profile.short_description, "We teach gardening.")
        self.assertEqual(ContentFactoryRun.objects.count(), 1)
        self.assertFalse(Ledger.objects.exists())

    def test_confirm_during_read_and_empty_fields_survive_late_delivery(self):
        company = self.company()
        jobs.sweep(timezone.now())
        self.post(self.edit(company, confirmProfile=True, shortDescription="Private work.", targetAudience=""),
                  "manual", 200)
        self.finish(ContentFactoryRun.objects.get())
        row = self.read(company)
        self.assertTrue(row["confirmed"])
        self.assertEqual(row["fields"]["shortDescription"], "Private work.")
        self.assertNotIn("targetAudience", row["researchReview"]["suggestions"])
        self.assertFalse(row["fields"]["targetAudience"])

    def test_changed_address_controls_late_delivery_and_cap(self):
        company = self.company()
        jobs.sweep(timezone.now())
        old = ContentFactoryRun.objects.get()
        body = self.edit(company, publicUrl="https://banksia.studio/Another")
        self.post(body, "correction", 200)
        self.assertEqual(self.finish(old), "superseded")
        jobs.sweep(timezone.now())
        new = self.read(company)
        self.assertEqual(new["reason"], "rate_limited")
        self.assertGreater(new["retryAfterSeconds"], 0)
        self.assertFalse(new["researchReview"]["suggestions"])
        self.assertEqual(len(self.sent), 1)
        self.post(self.edit(company, confirmProfile=True, shortDescription="Gardens."), "continue", 200)

    def test_only_review_fields_or_an_address_can_be_saved_at_a_time(self):
        company = self.company()
        original = self.read(company)
        base = self.edit(company, confirmProfile=True, shortDescription="Gardens for schools.")
        for extra in ({"registered": True}, {"publicUrl": "https://other.studio"},
                      {"competitors": "untyped"}, {"seedKeywords": [{"keyword": "wrong shape"}]},
                      {"seedKeywords": ["word"] * 25}):
            with self.subTest(extra=extra):
                self.post({**base, **extra}, "bad-input", 400)
        self.assertEqual(self.read(company), original)

    def test_manual_is_confirmed_without_lookup_and_other_company_has_no_read_access(self):
        company = self.company(MANUAL)
        jobs.sweep(timezone.now())
        self.assertEqual(self.read(company)["state"], "not_applicable")
        self.assertTrue(self.read(company)["confirmed"])
        self.assertFalse(self.sent)
        self.assertEqual(self.other.get(REVIEW, dict(companyId=company.pk, review=1)).status_code, 404)

    def test_advanced_edits_change_revision_and_etag(self):
        company = self.company()
        params = dict(companyId=company.pk, review=1)
        before = self.client.get(REVIEW, params)
        body = self.edit(company, confirmProfile=True, shortDescription="My previous input.")
        self.assertEqual(self.client.get(REVIEW, params, HTTP_IF_NONE_MATCH=before["ETag"]).status_code, 304)
        StartupProfile.objects.filter(organization=company.organization).update(short_description="Newer edits.")
        newer = self.client.get(REVIEW, params, HTTP_IF_NONE_MATCH=before["ETag"])
        self.assertEqual(newer.status_code, 200)
        self.assertEqual(self.post(body, "stale", 409)["reason"], "stale_profile")
        self.assertEqual(self.read(company)["fields"]["shortDescription"], "Newer edits.")
        self.assertFalse(self.read(company)["exempt"])

    def test_scheduled_topics_and_connection_cannot_consume_an_offer(self):
        from .website_models import WebsiteConnection
        company = self.company()
        connection = WebsiteConnection.objects.create(organization=company.organization,
                                                       github_repo="synthetic/garden")
        WebsiteJob.objects.create(connection=connection, kind=WebsiteJob.CONNECT)
        with (patch.object(first, "start_topic_batch", return_value=None) as start,
              patch.object(first, "_repeat_topic_batch") as again):
            now = timezone.now()
            first.sweep(now)
            # Both callers may have decided to start work before acquiring
            # the lock. The final guard must also run under the lock.
            self.assertIsNone(first._first_topics(company, company.organization))
            self.assertFalse(first._claim_topics_again(company.organization, {}, now))
            first.record_dispatch(company.organization, ContentFactoryRun(run_id="obsolete"), meta={"title": "Old"})
            state = first.read_state(company.organization)
            self.assertNotEqual(state.get("runId"), "obsolete")
            self.assertFalse(state.get("homepageMeta"))
            self.finish(ContentFactoryRun.objects.get())
            self.post(self.edit(company, confirmProfile=True, shortDescription="School gardens."), "accept", 200)
            first.sweep(now + timedelta(minutes=1))
            start.assert_not_called()
            again.assert_not_called()
        before = self.read(company)
        refusal = self.post(self.edit(company, publicUrl="https://new.studio/Other"), "move", 409)
        self.assertEqual(refusal["reason"], "assisted_change")
        self.assertEqual(self.read(company), before)
        self.assertEqual(ContentFactoryRun.objects.count(), 1)
        self.assertFalse(Ledger.objects.exists())

    def test_applied_legacy_read_needs_an_assisted_change(self):
        company = self.company()
        org = company.organization
        first._update_state(org, lambda _: {"appliedRunId": "legacy", "appliedAt": timezone.now().isoformat()})
        before = self.read(company)
        response = self.post(self.edit(company, publicUrl="https://new.studio"), "move", 409)
        self.assertEqual(response["reason"], "assisted_change")
        self.assertEqual(self.read(company), before)

    def test_correction_protects_legacy_billing_and_retires_only_the_old_alias(self):
        from .models import ContentFactoryJob
        company = self.company()
        profile = StartupProfile.objects.get(organization=company.organization)
        profile.domain_aliases = [company.domain, "other.studio"]
        profile.save()
        body = self.edit(company, publicUrl="https://new.studio")
        for domain in ("new.studio", company.domain):
            job = ContentFactoryJob.objects.create(domain=domain, billing_status="charged", job_id=str(uuid4()))
            self.assertEqual(self.post(body, "correction", 409)["reason"], "assisted_change")
            job.delete()
        self.post(body, "correction", 200)
        profile.refresh_from_db()
        self.assertCountEqual(profile.domain_aliases, ["other.studio", "new.studio"])

    def test_late_completion_cannot_reverse_a_terminal_timeout(self):
        company = self.company()
        now = timezone.now()
        jobs.sweep(now)
        run = ContentFactoryRun.objects.get()
        first.apply_first_profile(run, now=now + first.STALE_RUN_AFTER + timedelta(seconds=1))
        self.assertEqual(self.read(company)["reason"], "timeout")
        self.assertEqual(self.finish(run), "already_applied")
        self.assertFalse(self.read(company)["researchReview"]["suggestions"])
        self.post(self.edit(company, confirmProfile=True, shortDescription="School gardens."), "manual", 200)
        self.assertTrue(self.read(company)["confirmed"])

    def test_empty_read_can_be_finished_by_hand(self):
        company = self.company()
        jobs.sweep(timezone.now())
        self.finish(ContentFactoryRun.objects.get(), {})
        self.assertEqual(self.read(company)["reason"], "empty_result")
        self.post(self.edit(company, confirmProfile=True, shortDescription="School gardens."), "manual", 200)
        self.assertTrue(self.read(company)["confirmed"])

    def test_unavailable_research_cannot_force_a_purchase(self):
        with override_settings(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=False):
            company = self.company()
            jobs.sweep(timezone.now())
            self.assertEqual(self.read(company)["reason"], "insufficient_points")
            self.post(self.edit(company, confirmProfile=True, shortDescription="Gardens."), "manual", 200)
            self.assertFalse(Ledger.objects.exists() or self.sent)

    def test_rollback_retains_committed_receipt_and_disables_new_work(self):
        company = self.company()
        with override_settings(MY_STARTUP_INTAKE_ENABLED=False):
            self.assertEqual(self.post(SITE, "site", 200)["id"], str(company.pk))
            jobs.sweep(timezone.now())
            self.assertFalse(self.read(company)["canConfirm"])
            self.assertFalse(self.sent)
            self.assertEqual(self.post(MANUAL, "fresh", 409)["reason"], "intake_unavailable")
            self.assertEqual(VibeRaisingCompany.objects.count(), 1)


@override_settings(**ENABLED)
class LookupTests(LookupScenarios, TestCase):
    pass
