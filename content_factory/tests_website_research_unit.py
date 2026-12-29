"""Framework-independent test doubles. No Django test runner or database setup."""
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace as Row
from unittest import TestCase
from unittest.mock import patch

from django.utils import timezone
from rest_framework.exceptions import Throttled

from . import website_research as research
from . import website_research_jobs as jobs
from . import startup_first_profile as first
from . import startup_onboarding
from . import vibe_marketing_views as views
from . import billing
from .tests_website_review import EXAMPLE


class WebsiteReadLifecycle(TestCase):
    def setUp(self):
        self.r = deepcopy(EXAMPLE["read"])
        self.user = Row(pk=1)
        self.org = Row(pk=42, domain=self.r["domain"], seed_keywords=["planters"], competitors=[])
        self.result = {"autofill": {"researchReview": {k: self.r[k] for k in ("schemaVersion", "sources", "suggestions")}}}
        self.run = Row(status="completed", result=self.result, run_id="worker", organization_id=42,
                       workflow=jobs.ACTION, domain=self.r["domain"])
        research._begin(self.r, self.user)
        self.run.run_request = dict(company_id=self.r["companyId"], organization_id="42", research_version=1,
                                    client_request_id=jobs._key(self.r), site_revision=self.r["siteRevision"],
                                    public_url=self.r["publicUrl"], research_depth="first_profile")

    def test_callback_scope(self):
        self.assertTrue(jobs.matches(self.org, self.r, self.run))
        for k, v in (("organization_id", "7"), ("company_id", "sibling"), ("site_revision", 3),
                     ("client_request_id", "retry-1"), ("public_url", "https://sunroom.example/")):
            with self.subTest(k=k), patch.dict(self.run.run_request, {k: v}):
                self.assertFalse(jobs.matches(self.org, self.r, self.run))

    def test_no_auto_apply_or_topics(self):
        state = {research.KEY: self.r, "seedKeywordsSource": "research"}
        strategy = {first.FIRST_PROFILE_KEY: state}
        config = Row(pillar_strategy=strategy)
        with patch.object(first, "one_field_start_enabled", return_value=True):
            self.assertEqual(first.apply_first_profile(self.run)["status"], "review_only")
        self.assertFalse(first._topics_due({**state, "topicBatchAttemptedAt": "2026-01-01"}, timezone.now()))
        self.assertEqual(startup_onboarding.read_status(config, True), "running")
        jobs.finish(self.r, self.run)
        self.assertEqual(self.r["phase"], "ready")
        self.assertEqual(self.r["review"], "pending")
        self.assertIsNone(self.r["acceptedProfileRevision"])
        self.assertEqual(startup_onboarding.read_status(config, True), "done")
        self.assertEqual(startup_onboarding.search_terms(Row(seed_keywords=["guess"]), config), [])
        self.assertEqual(len(self.r["suggestions"]), 8)
        self.assertNotIn("topicBatchRunId", state)

    def test_compact_projection_and_manual_edit(self):
        result = views._compact_autofill_payload_from_sources([self.result])
        self.assertEqual(result["researchReview"]["suggestions"][0]["id"], "line")
        saved = self.r["savedValues"]
        self.r["fieldHashes"] = {k: research.fingerprint(v) for k, v in saved.items()}
        research._synchronize(self.r, saved, ["targetAudience"])
        self.assertEqual(self.r["profileRevision"], 13)
        self.assertIn("targetAudience", self.r["touchedFields"])
        research._synchronize(self.r, {**saved, "targetAudience": "Changed on phone"})
        with self.assertRaises(research.Conflict):
            research.check_version(self.r["profileRevision"], 13)
        with self.assertRaises(research.Conflict):
            research.check_version(1, True)

    def test_partial_and_empty(self):
        for result in ({"autofill": {"researchQuality": {"status": "fallback"}}},
                       {"autofill": {**self.result["autofill"], "partial": True}}, {}):
            with self.subTest(result=result):
                self.run.result = result
                jobs.finish(self.r, self.run)
                self.assertEqual(self.r["phase"], "partial")
                self.assertIsNone(self.r.get("acceptedProfileRevision"))

    def test_one_transient_retry_same_lookup_fresh_key(self):
        original, key = self.r["lookupId"], jobs._key(self.r)
        self.run.status, self.run.result = "failed", {"retryable": True}
        jobs.finish(self.r, self.run)
        self.assertEqual(self.r["phase"], "queued")
        self.assertEqual(self.r["lookupId"], original)
        self.assertNotEqual(jobs._key(self.r), key)
        self.assertFalse(jobs.matches(self.org, self.r, self.run))
        jobs.finish(self.r, self.run)
        self.assertEqual((self.r["phase"], self.r["attempt"]), ("failed", 1))

    def test_terminal_failures_do_not_publish_data(self):
        for status, phase in (("cancelled", "cancelled"), ("blocked", "blocked"), ("denied", "blocked")):
            self.run.status = status
            jobs.finish(self.r, self.run)
            self.assertEqual(self.r["phase"], phase)
            self.assertEqual(self.r["suggestions"], [])

    def _admit(self, *, free=True, reserve=None, quote=0, balance=2):
        def stamp(p, **kwargs):
            p.update(roo_points_authorized=True, roo_points_cost=quote)
        with (patch.object(jobs, "_mutate", side_effect=lambda org, claimed, fn: fn(self.r) or True),
              patch.object(views, "_roo_points_balance_for_user", return_value=balance),
              patch.object(views, "_mark_roo_points_gate_authorized", side_effect=stamp),
              patch.object(billing, "get_content_factory_ai_agent_required_points", return_value=6),
              patch.object(billing, "free_setup_actions", return_value=[jobs.ACTION] if free else []),
              patch.object(billing, "reserve_free_setup_use", side_effect=reserve) as quota):
            auth = jobs._permit(self.user, self.org, self.r)
            return auth, quota.call_count

    def test_waiver_reserved_once_across_recovery(self):
        result, count = self._admit(reserve=lambda *_: ("quota", "use"))
        self.assertEqual(count, 1)
        self.assertEqual(result["roo_points_cost"], 0)
        self.assertEqual(self._admit()[1], 0)

    def test_no_charge_no_waiver_on_refusal_or_funded_account(self):
        for quote in (None, True, 1):
            self.assertEqual(self._admit(quote=quote), (None, 0))
            self.assertEqual(self.r["reason"], "unavailable")
        self.assertEqual(self._admit(free=False), (None, 0))
        self.assertEqual(self.r["reason"], "balance_required")
        self.assertEqual(self._admit(balance=12)[1], 0)

    def test_rate_limit(self):
        self.assertEqual(self._admit(reserve=Throttled(wait=90)), (None, 1))
        self.assertEqual(self.r["reason"], "rate_limited")
        self.assertGreater(jobs.parse_datetime(self.r["retryAt"]), timezone.now() + timedelta(seconds=85))

    def test_accepted_snapshot_only_for_explicit_ideas(self):
        with (patch.object(research, "settings", Row(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=True)),
              patch("content_factory.first_article_entitlement.topic_batch_free", return_value=True),
              patch("content_factory.research_workspace.research_paused", return_value=False)):
            company = Row(name="Sunroom", organization=self.org)
            config = Row(company_context="")
            self.assertFalse(research._can_request(company, self.user, None, self.r))
            self.r.update(review="saved", acceptedProfileRevision=self.r["profileRevision"])
            self.assertTrue(research._can_request(company, self.user, config, self.r))
            self.r.update(requiresConfirmation=["seedKeywords"])
            self.assertFalse(research._can_request(company, self.user, config, self.r))
            self.org.competitors = ["shop.other.example"]
            self.assertTrue(research._can_request(company, self.user, config, self.r))
            self.r["excludedCompetitors"] = ["other.example"]
            self.assertFalse(research._can_request(company, self.user, config, self.r))
            self.r["requiresConfirmation"] = []
            self.r["ideaKey"] = "first-ideas"
            self.assertFalse(research._can_request(company, self.user, config, self.r))


    def test_read_dispatch_review_save_and_second_device_without_a_database(self):
        """Exercise the actual service calls, replacing only storage, membership and transport."""
        from unittest.mock import Mock
        from founder_tools import services
        from .models import OrganizationContentConfig

        profile = Row(short_description="", target_audience="", problem_solved="")
        org = Row(pk=42, domain=self.org.domain, competitors=[], seed_keywords=[], company_linkedin_url="",
                  startup_profile=profile, founder_companies=Mock(), refresh_from_db=Mock())
        company = Row(pk=self.r["companyId"], name="Sunroom", organization=org, organization_id=42,
                      location="Melbourne", refresh_from_db=Mock(), closed_at=None)
        org.founder_companies.filter.return_value.first.return_value = company
        config = Row(organization_id=42, pillar_strategy={"other": "kept"}, company_context="", brand_name="",
                     refresh_from_db=Mock(), save=Mock())
        context = Row(company=company, organization=org, profile=Row(user=self.user))
        self.user.is_active = True

        def persist(*, data, **kwargs):
            for field, value in data.items():
                target = org if field in ("competitors", "seedKeywords") else config if field == "companyContext" else profile
                setattr(target, research.FIELDS[field], value)

        def dispatch(*, endpoint, payload, workflow, **kwargs):
            self.assertEqual(endpoint, "website-research")
            self.assertEqual(workflow, "startup_autofill")
            self.assertEqual(payload["public_url"], self.r["publicUrl"])
            self.assertTrue(payload["draft_mode"] and payload["draft_only"])
            self.assertFalse(payload["persist"])
            self.assertEqual(payload["roo_points_cost"], 0)
            self.assertEqual(payload["research_version"], 1)
            self.run.run_request = payload
            return self.run

        with (patch.object(research, "enabled", return_value=True),
              patch.object(first, "_locked_config", return_value=config),
              patch.object(OrganizationContentConfig.objects, "filter") as configs,
              patch.object(jobs, "wake_after_commit") as wake,
              patch.object(services, "organization_owner_user_id", return_value=1),
              patch.object(services, "apply_shared_startup_details", side_effect=persist) as writes,
              patch.object(services, "get_founder_company_context", return_value=context),
              patch.object(services, "founder_actor_id_for_user", return_value="test-account"),
              patch("content_factory.service_capabilities.writable", return_value=True),
              patch.object(views, "_get_config", return_value=config),
              patch.object(views, "_queue_content_factory_run", side_effect=dispatch) as queue,
              patch.object(jobs, "_mutate", return_value=True),
              patch.object(jobs, "_permit", return_value={"roo_points_cost": 0}),
              patch.object(research, "_can_request", return_value=False)):
            configs.return_value.first.return_value = config
            research.record_site(company, self.user, self.r["publicUrl"] + "?tracking=secret",
                                 creating=True, supplied=["name"])
            wake.assert_called_once_with(42)
            state = config.pillar_strategy[first.FIRST_PROFILE_KEY]
            review = state[research.KEY]
            self.assertEqual(research.read(company, self.user).data["phase"], "queued")
            run = jobs._dispatch(org, self.user, review)
            self.assertTrue(jobs.matches(org, review, run))
            jobs.finish(review, run)
            before = research.read(company, self.user).data
            self.assertEqual(before["savedValues"]["shortDescription"], "")
            self.assertEqual(before["review"], "pending")
            writes.assert_not_called()
            body = self.body_for(before)
            research.save_review(company, self.user, body)
            research.save_review(company, self.user, body)
            after = research.read(company, self.user).data
            self.assertEqual(after["review"], "saved")
            self.assertEqual(after["acceptedProfileRevision"], after["profileRevision"])
            self.assertIsNone(after["topicBatchRunId"])
            self.assertEqual(after["approvedValues"], after["savedValues"])
            for field in ("competitors", "companyContext", "targetAudience", "seedKeywords"):
                self.assertEqual(after["savedValues"][field], EXAMPLE["afterSave"][field])
            snapshot = research.snapshot(org, config)["accepted_profile"]
            self.assertEqual(snapshot["excluded_competitors"], ["opengarden.example"])
            self.assertEqual(snapshot["org_id"], "42")
            self.assertIn("target_audience", snapshot["affirmed_fields"])
            self.assertNotIn("company_context", snapshot["affirmed_fields"])
            self.assertEqual(config.pillar_strategy["other"], "kept")
            with self.assertRaises(research.Conflict):
                research.save_review(company, self.user, dict(body, operationId="different"))
            research.save_review(company, self.user, dict(self.body_for(after), operationId="same-approval"))
            self.assertEqual(research.read(company, self.user).data, after)
            self.assertEqual((queue.call_count, writes.call_count), (1, 1))

    @staticmethod
    def body_for(review):
        return dict(EXAMPLE["save"]["researchReview"], siteRevision=review["siteRevision"],
                    expectedProfileRevision=review["profileRevision"], lookupId=review["lookupId"],
                    reviewVersion=review["reviewVersion"])


    def test_reconfirm_after_changing_site(self):
        saved = dict(name="Sunroom", companyContext="Prior read", competitors=["old.example"], targetAudience="New")
        review = {"requiresConfirmation": ["competitors", "companyContext"]}
        self.assertEqual(research.approved_values(review, saved),
                         dict(name="Sunroom", companyContext="", competitors=[], targetAudience="New"))
        self.assertEqual(saved["competitors"], ["old.example"])

    def test_recover_same_ideas_grant_only_at_expiry_and_for_original_user(self):
        company = Row(pk=self.r["companyId"], name="Sunroom", organization=self.org)
        config = Row(company_context="")
        now = timezone.now()
        intent = dict(actor="1", until=(now + timedelta(seconds=20)).isoformat(), revision=self.r["profileRevision"])
        self.r.update(review="saved", acceptedProfileRevision=self.r["profileRevision"], ideaKey="approved:once",
                      ideaIntent=intent)
        with (patch.object(research, "settings", Row(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=True)),
              patch("content_factory.first_article_entitlement.topic_batch_quote_free", return_value=True) as quote,
              patch("content_factory.research_workspace.research_paused", return_value=False)):
            self.assertFalse(research._can_request(company, self.user, config, self.r))
            intent["until"] = (now - timedelta(seconds=1)).isoformat()
            self.assertFalse(research._can_request(company, Row(pk=2), config, self.r))
            self.assertTrue(research._can_request(company, self.user, config, self.r))
            self.assertEqual(quote.call_count, 1)
            self.assertTrue(quote.call_args.args[2].startswith("approved-ideas:"))

    def test_dispatch_recovery_uses_only_the_original_scoped_key(self):
        from workflow_runs.models import ContentFactoryRun
        revision = self.r["profileRevision"]
        self.r.update(acceptedProfileRevision=revision, ideaKey="original",
                      ideaIntent={"revision": revision, "actor": "1"})
        config = Row(pillar_strategy={})
        with patch.object(ContentFactoryRun.objects, "filter") as runs:
            runs.return_value.exclude.return_value.values_list.return_value.first.return_value = "resolved-ideas"
            self.assertEqual(research._topic_batch(self.org, config, {}, self.r), "resolved-ideas")
            self.assertEqual(runs.call_args.kwargs["run_request__client_request_id"], research._dispatch_key(self.r))
            self.assertEqual(runs.call_args.kwargs["organization"], self.org)
            self.assertEqual(runs.call_args.kwargs["run_request__accepted_profile__public_url"], self.r["publicUrl"])
            self.assertEqual(runs.call_args.kwargs["run_request__accepted_profile_revision"], revision)
            self.r["profileRevision"] += 1
            self.assertIsNone(research._topic_batch(self.org, config, {}, self.r))
            runs.assert_called_once()

    def test_paused_or_moved_site_cannot_route_to_a_previous_batch(self):
        from workflow_runs.models import ContentFactoryRun
        self.r["acceptedProfileRevision"] = self.r["profileRevision"]
        config = Row(pillar_strategy={})
        state = {"topicBatchRunId": "previous"}
        with patch.object(ContentFactoryRun.objects, "filter") as runs:
            with patch("content_factory.research_workspace.research_paused", return_value=True):
                self.assertIsNone(research._topic_batch(self.org, config, state, self.r))
            self.org.domain = "other.example"
            self.assertIsNone(research._topic_batch(self.org, config, state, self.r))
            runs.assert_not_called()

    def test_partial_reasons_do_not_claim_success(self):
        for reason, display in (("unreachable", "unreachable"), ("unsupported_redirect", "unsupported_redirect"),
                                ("thin_page", "thin_page"), ("deadline", "timeout"), ("unknown", "no_result")):
            self.run.result = {"autofill": {"researchQuality": {"status": "fallback", "fallbackReason": reason}}}
            jobs.finish(self.r, self.run)
            self.assertEqual((self.r["phase"], self.r["reason"]), ("partial", display))
            self.assertEqual(self.r["review"], "pending")


    def test_prior_website_list_is_not_reintroduced_by_one_addition(self):
        saved = {"competitors": ["old.example", "new.example"]}
        review = {"requiresConfirmation": ["competitors"],
                  "heldItems": {"competitors": [research.fingerprint("old.example")]}}
        self.assertEqual(research.approved_values(review, saved), {"competitors": ["new.example"]})
        self.assertEqual(saved["competitors"], ["old.example", "new.example"])

    def test_queued_acknowledgement_cannot_resurrect_or_regress_a_callback(self):
        from unittest.mock import Mock
        for workflow in ("startup_autofill", "auto_discovery"):
            for state in ("cancelled", "completed", "failed", "running"):
                with self.subTest(workflow=workflow, state=state):
                    rows = Mock()
                    receipt = Row(organization_id=42, run_request={"client_request_id": "dispatch"},
                                  workflow=workflow, domain="sunroom.example", status=state, current_step="review",
                                  result={"complete": True}, error="before", github_repo="", slack_user_id="", save=Mock())
                    rows.get_or_create.return_value = receipt, False
                    payload = dict(client_request_id="dispatch", roo_points_cost=0, research_version=1)
                    with (patch.object(views, "_persist_web_article_billing_to_job"),
                          patch.object(views, "_merge_job_billing_into_run_request")):
                        result = views._merge_run_receipt(rows, {"organization_id": "42"}, payload, workflow,
                                                          "worker", "sunroom.example", "", "test", {"status": "queued"}, {})
                    self.assertEqual(result.status, state)
                    self.assertEqual(result.error, "before")
                    self.assertEqual(result.run_request["roo_points_cost"], 0)

    def test_v1_pause_never_starts_a_legacy_apply(self):
        self.run.run_request["research_version"] = 1
        with (patch.object(research, "enabled", return_value=False),
              patch.object(first, "one_field_start_enabled", return_value=True),
              patch.object(first, "_final_apply") as legacy):
            self.assertEqual(jobs.sweep(), {"status": "disabled"})
            self.assertEqual(first.apply_first_profile(self.run)["status"], "review_only")
            legacy.assert_not_called()


    def test_explicit_free_request_is_separate_and_replayed_only_once(self):
        from contextlib import nullcontext
        from unittest.mock import Mock
        from founder_tools import membership, services
        from rest_framework.response import Response
        from workflow_runs.models import ContentFactoryRun
        from .models import OrganizationContentConfig
        company = Row(pk=self.r["companyId"], name="Sunroom", organization=self.org, organization_id=42,
                      refresh_from_db=Mock())
        state = {research.KEY: self.r}
        config = Row(organization_id=42, company_context="", pillar_strategy={first.FIRST_PROFILE_KEY: state})
        self.r["fieldHashes"] = {k: research.fingerprint(v) for k, v in research.values(company, config).items()}
        request = Row(user=self.user, path="/api/v1/my-startup/vibe-marketing/autofill/", data={
            "companyId": company.pk, "draftOnly": True, "draftMode": True, "researchAction": "find_ideas",
            "siteRevision": self.r["siteRevision"], "profileRevision": self.r["profileRevision"], "operationId": "op-a"})
        with (patch.object(research, "enabled", return_value=True),
              patch.object(research.transaction, "atomic", side_effect=nullcontext),
              patch.object(membership, "companies_for_user") as companies,
              patch.object(membership, "lock_company_edit", return_value=company),
              patch.object(services, "user_may_use_organization", return_value=True),
              patch.object(services, "get_founder_company_context", return_value=Row(company=company)),
              patch.object(research, "_lock", return_value=(config, state, self.r)),
              patch.object(research, "_write") as persist,
              patch.object(services, "organization_owner_user_id", return_value=1),
              patch.object(OrganizationContentConfig.objects, "filter") as configs,
              patch.object(ContentFactoryRun.objects, "filter") as runs,
              patch.object(first, "_update_state", side_effect=lambda org, fn: fn(state)),
              patch.object(research, "settings", Row(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=True)),
              patch("content_factory.first_article_entitlement.topic_batch_free", return_value=True),
              patch("content_factory.research_workspace.research_paused", return_value=False),
              patch.object(views, "start_article_research", return_value=Response({"runId": "ideas"}, status=202)) as start):
            companies.return_value.filter.return_value.first.return_value = company
            configs.return_value.first.return_value = config
            runs.return_value.exclude.return_value.values_list.return_value.first.return_value = "ideas"
            with self.assertRaises(research.Conflict):
                research.route_action(request, company.pk)
            start.assert_not_called()
            self.r.update(phase="ready", review="saved", acceptedProfileRevision=self.r["profileRevision"])
            for op in ("op-a", "op-a", "second-device"):
                request.data["operationId"] = op
                response = research.route_action(request, company.pk)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["topicBatchRunId"], "ideas")
                self.assertNotIn("find_ideas", response.data["allowedActions"])
            self.assertEqual(research.read(company, self.user).data["topicBatchRunId"], "ideas")
            self.assertEqual(runs.call_args.kwargs, dict(
                organization=self.org, domain=self.r["domain"], workflow="auto_discovery", run_id="ideas",
                run_request__accepted_profile_revision=self.r["profileRevision"],
                run_request__accepted_profile__public_url=self.r["publicUrl"], run_request__accepted_profile__org_id="42"))
            self.r["profileRevision"] += 1
            with self.assertRaises(research.Conflict):
                research.route_action(request, company.pk)
            self.assertIsNone(research.read(company, self.user).data["topicBatchRunId"])
            start.assert_called_once()
            persist.assert_called_once()
            self.assertFalse(persist.call_args.kwargs["wake"])
            self.assertEqual(start.call_args.kwargs["data"]["expectedCostPoints"], 0)
            self.assertEqual(start.call_args.kwargs["data"]["requestedTopicCount"], 4)
            self.assertEqual(start.call_args.kwargs["required_revision"], request.data["profileRevision"])
            self.assertEqual(state["topicBatchRunId"], "ideas")

    def test_corrected_site_uses_only_current_inputs_for_search_and_article(self):
        from unittest.mock import Mock
        from founder_tools import services
        from rest_framework.response import Response
        from . import content_first_article as cards, editorial_default_brief as defaults
        from .models import OrganizationContentConfig

        profile = Row(short_description="Old shop.", target_audience="Old readers", problem_solved="Old problem")
        self.org.startup_profile = profile
        self.org.founder_companies = Mock()
        self.org.competitors = ["site.example", "manual.example", "shop.blocked.example"]
        self.org.seed_keywords = ["website term", "manual term"]
        company = Row(pk=self.r["companyId"], name="Sunroom", organization=self.org, organization_id=42,
                      refresh_from_db=Mock(), closed_at=None)
        self.org.founder_companies.filter.return_value.first.return_value = company
        config = Row(organization_id=42, company_context="Old overview", save=Mock(), refresh_from_db=Mock())
        self.r.update(derivedFields=["targetAudience", "problemSolved", "companyContext", "shortDescription",
                                     "competitors", "seedKeywords"],
                      derivedItems={"competitors": [research.fingerprint("site.example")],
                                    "seedKeywords": [research.fingerprint("website term")]},
                      affirmed=["shortDescription", "targetAudience", "problemSolved"],
                      excludedCompetitors=["blocked.example"], acceptedProfileRevision=self.r["profileRevision"])
        self.r["fieldHashes"] = {k: research.fingerprint(v) for k, v in research.values(company, config).items()}
        config.pillar_strategy = {first.FIRST_PROFILE_KEY: {research.KEY: self.r, "topicBatchRunId": "old-ideas"}}
        old = {"id": "old", "status": "approved", "description": "Old readers"}
        context = Row(company=company, organization=self.org)
        with (patch.object(research, "enabled", return_value=True),
              patch.object(first, "_locked_config", return_value=config),
              patch.object(OrganizationContentConfig.objects, "filter") as configs,
              patch.object(jobs, "wake_after_commit"), patch.object(services, "guard_research_correction"),
              patch.object(services, "organization_owner_user_id", return_value=1),
              patch.object(cards, "_catalog", return_value={"audience_options": [old]}),
              patch.object(defaults, "catalog_payload", return_value={"audience_options": [old]}),
              patch.object(views, "_get_config", return_value=config),
              patch.object(views, "founder_actor_id_for_user", return_value="test-account"),
              patch.object(views, "_charge_roo_points_for_content_island_topic_generation",
                           return_value=(None, None, Response(status=409))) as before_billing):
            configs.return_value.first.return_value = config
            research.record_site(company, self.user, "https://sunroom.example/new")
            reviewed = research.read(company, self.user).data
            self.assertIsNone(reviewed["topicBatchRunId"])
            self.assertEqual(reviewed["savedValues"]["targetAudience"], "Old readers")
            self.assertEqual(reviewed["approvedValues"], {
                "name": "Sunroom", "targetAudience": "", "problemSolved": "", "shortDescription": "",
                "companyContext": "", "competitors": ["manual.example"], "seedKeywords": ["manual term"]})
            self.assertEqual(cards.own_words(self.org, config), {})
            facts = cards.profile_facts(company, self.org, config)
            self.assertIsNone(cards.audience_for(self.org, config, facts))
            self.assertEqual(defaults.start_brief({"editorial_catalog": {}}, {}, country="AU",
                startup_name="Sunroom", reviewed_reader="").state, "ask")
            existing = {"editorial_brief": {"audience_id": "old", "audience_version": 1}}
            self.assertIs(cards.with_current_plan(context, self.user, config, existing), existing)
            views.start_article_research(user=self.user, context=context, data={})
            approved = before_billing.call_args.kwargs["payload"]["accepted_profile"]
            self.assertEqual(approved["public_url"], "https://sunroom.example/new")
            self.assertEqual(approved["competitors"], ["manual.example"])
            self.assertEqual(approved["seed_keywords"], ["manual term"])
            self.assertEqual(approved["excluded_competitors"], ["blocked.example"])
            self.assertEqual(approved["company_context"], "")
            self.assertEqual(approved["target_audience"], "")
            self.assertNotIn("target_audience", approved["affirmed_fields"])
            profile.target_audience = "Families growing food on shared rooftops"
            facts = cards.profile_facts(company, self.org, config)
            self.assertEqual(cards.audience_for(self.org, config, facts)["description"], profile.target_audience)
            self.org.domain = "different.example"
            self.assertEqual(cards.own_words(self.org, config), {})
            with self.assertRaises(research.Conflict):
                views.start_article_research(user=self.user, context=context, data={})
            before_billing.assert_called_once()
