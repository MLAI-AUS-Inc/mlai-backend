"""Combined dashboard, Add, Joining, Pulse and website contracts with synthetic records."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.account_cookies import ACCESS_COOKIE
from community_chat.account_sessions import issue_account_session
from community_chat.models import CommunityMemberProfile
from content_factory import startup_first_profile as first, startup_intake_lookup as jobs
from content_factory.models import OrganizationContentConfig
from content_factory.self_heal_testing import make_p2_org
from content_factory.tests_startup_intake_lookup import RESULT, REVIEW
from founder_tools import membership, startup_team as teams
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile, StartupMembership
from founder_tools.tests_startup_intake import FLAGS, ROOT, MANUAL, COMPANIES, SITE, TEAM, IntakeCases, _client
from organizations.models import Organization
from startup_updates.models import MonthlyUpdateDraft
from workflow_runs.models import ContentFactoryRun

DASHBOARD = ROOT + "founder-tools/profile/?dashboard=1"
SELECT = ROOT + "founder-tools/active-company/"
PULSE = "/api/v1/community-chat/startups/"
ORIGIN = "https://chat.fixture.test"
OPTIONS = {**FLAGS, "MY_STARTUP_WEBSITE_RESEARCH_ENABLED": True, "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED": True,
           "COMMUNITY_CHAT_ALLOWED_ORIGINS": [ORIGIN], "MY_STARTUP_TEAM_DOMAIN_AUTO_JOIN_ENABLED": False}


@override_settings(**OPTIONS)
class CombinedDashboardTests(IntakeCases, TestCase):
    def browser(self):
        grant = issue_account_session(self.owner, SimpleNamespace(
            client_id="web", device_name="Test browser", platform="web", public_key=uuid4().hex * 2,
            installation_id=str(uuid4()), origin=ORIGIN))
        browser = APIClient()
        browser.cookies[ACCESS_COOKIE] = grant.access_token
        browser.credentials(HTTP_ORIGIN=ORIGIN)
        return browser

    @contextmanager
    def passive(self):
        with (CaptureQueriesContext(connection) as queries,
              self.captureOnCommitCallbacks(execute=False) as callbacks,
              patch("content_factory.vibe_marketing_views._queue_content_factory_run") as queue,
              patch("content_factory.vibe_marketing_views._call_content_factory_run_status") as poll,
              patch("founder_tools.views.queue_domain_claim_alert") as alert,
              patch("founder_tools.startup_team._notify") as notify,
              patch("content_factory.startup_intake_lookup.wake") as wake):
            yield
        writes = [q["sql"][:150] for q in queries if q["sql"].lstrip().upper().startswith(
            ("INSERT", "DELETE", "UPDATE", "REPLACE", "CREATE", "ALTER", "DROP"))]
        self.assertEqual(writes, [])
        self.assertEqual(callbacks, [])
        for side_effect in (queue, poll, alert, notify, wake):
            side_effect.assert_not_called()

    def get(self, path, *, via=None, **query):
        response = (via or self.client).get(path, query)
        self.assertEqual(response.status_code, 200, (path, getattr(response, "data", None)))
        self.assertIn("no-store", response["Cache-Control"])
        return response.data

    def review(self, company, **query):
        return self.get(REVIEW, companyId=str(company.pk), review=1, researchVersion=1, **query)

    def visit(self, browser, company):
        scope = {"company_id": str(company.pk), "dashboard": "1"}
        profile = self.get(DASHBOARD, via=browser)
        self.assertTrue(profile["dashboard"]["passiveJourney"])
        row = profile["dashboard"]["companies"][str(company.pk)]
        self.assertEqual(row["canConfirmWebsite"], bool(company.organization_id))
        self.get(COMPANIES, via=browser, dashboard=1)
        self.get(ROOT + "auth/me/", via=browser)
        self.get(ROOT + "points/me/balance/", via=browser)
        summary = self.get(ROOT + "vibe-marketing/bootstrap/", via=browser, view="dashboard", **scope)
        if company.organization_id:
            self.assertEqual(summary["websiteRevision"], row["websiteRevision"])
        self.get(PULSE + "bootstrap/", via=browser, dashboard=1)
        self.get(PULSE + "runs/", via=browser, **scope)
        self.get(PULSE + "updates/", via=browser, **scope)
        if company.organization_id:
            self.get(REVIEW, via=browser, review=1, researchVersion=1, summary=1, **scope)
            self.get(REVIEW, via=browser, review=1, summary=1, **scope)
        return self.get(ROOT + "journey/", via=browser, onboarding=3, company_id=str(company.pk))

    def test_no_writes_first_visit_older_record_refresh_or_switch(self):
        CommunityMemberProfile.objects.create(user=self.owner, status="approved")
        browser = self.browser()
        with self.passive():
            self.assertEqual(self.get(DASHBOARD, via=browser)["companies"], [])
            self.assertEqual(self.get(COMPANIES, via=browser, dashboard=1), [])
            self.get(PULSE + "bootstrap/", via=browser, dashboard=1)
        self.assertFalse(VibeRaisingProfile.objects.exists())
        profile = VibeRaisingProfile.objects.create(user=self.owner, role="founder")
        old = VibeRaisingCompany.objects.create(profile=profile, name="Before websites")
        other = VibeRaisingCompany.objects.create(profile=profile, name="Other")
        with self.passive():
            for _ in range(2):
                journey = self.visit(browser, old)
                self.assertFalse(journey["website"]["hasWebsite"])
                self.assertEqual(journey["companyId"], str(old.pk))
        profile.refresh_from_db()
        self.assertIsNone(profile.active_company_id)
        response = browser.post(SELECT, {"companyId": str(other.pk)}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        profile.refresh_from_db()
        self.assertEqual(profile.active_company_id, other.pk)
        self.assertFalse(Organization.objects.exists())
        self.assertFalse(OrganizationContentConfig.objects.exists())

    def test_chat_private_draft_two_sessions_and_exact_path_survive_site_attachment(self):
        CommunityMemberProfile.objects.create(user=self.owner, status="approved")
        browser, second = self.browser(), self.browser()
        manual = {**MANUAL, "name": "Banksia Studio", "shortDescription": "We plant gardens for schools."}
        company = VibeRaisingCompany.objects.get(pk=self.post(manual, "manual", via=browser)["id"])
        scope = {"companyId": str(company.pk)}
        result = browser.post(PULSE + "updates/", {
            **scope, "month": "December", "year": 2026, "saveMode": "draft",
            "audienceVisibility": ["just_me"], "summary": "We planned a garden.",
        }, format="json")
        self.assertIn(result.status_code, (200, 201), result.data)
        draft = result.data["update"]
        before = (company.organization_id, company.organization.domain, StartupMembership.objects.get().pk)
        self.assertTrue(before[1].endswith(".invalid"))
        with self.passive():
            self.visit(second, company)
        body = self.edit(company, publicUrl=SITE["publicUrl"])
        with self.captureOnCommitCallbacks(execute=True):
            self.post(body, "attach", 200, via=browser)
            self.post(body, "attach", 200, via=second)
        self.wake.assert_called_once()
        company.refresh_from_db()
        self.assertEqual((company.organization_id, company.organization.domain, StartupMembership.objects.get().pk), before)
        self.assertEqual(MonthlyUpdateDraft.objects.count(), 1)
        self.assertEqual(VibeRaisingCompany.objects.count(), 1)
        with self.passive():
            journey = self.visit(second, company)
            self.assertTrue(journey["website"]["hasWebsite"])
            self.assertEqual(journey["website"]["domain"], SITE["domain"])
            header = self.get(DASHBOARD, via=second)
            self.assertNotIn(".invalid", str(header))
            facts = header["dashboard"]["companies"][str(company.pk)]
            self.assertEqual((facts["publicUrl"], facts["websiteRevision"]), ("https://www.banksia.studio/Project", 1))
            for session in browser, second:
                history = self.get(PULSE + "updates/", via=session, dashboard=1, **scope)
                detail = self.get(PULSE + f"updates/{draft['id']}/", via=session, **scope)
                for result in (history["updates"][0], detail["update"]):
                    for key in ("id", "month", "revisionId", "audienceVisibility"):
                        self.assertEqual(draft[key], result[key], key)
                self.assertEqual(history["updates"][0]["audienceVisibility"], ["just_me"])
        self.assertEqual(self.other.get(PULSE + "updates/", scope).status_code, 404)

    def test_no_implicit_fallback_explicit_version_summary_cache_and_visibility(self):
        company = self.company()
        params = {"companyId": str(company.pk), "review": 1}
        with self.passive():
            self.assertNotIn("dashboard", self.get(ROOT + "founder-tools/profile/"))
            for add, rich in ((True, False), (False, True), (True, True), (False, False)):
                with self.settings(MY_STARTUP_INTAKE_ENABLED=add, MY_STARTUP_WEBSITE_RESEARCH_ENABLED=rich):
                    profile = self.get(DASHBOARD)
                    self.assertEqual("startupIntake" in profile, add)
                    self.assertEqual("websiteResearchVersion" in profile, rich)
                    response = self.client.get(REVIEW, {**params, "researchVersion": 1})
                    self.assertEqual(response.status_code, 200 if rich else 404)
            tags = set()
            for rich in (False, True):
                query = {**params, **({"researchVersion": 1} if rich else {})}
                detail = self.client.get(REVIEW, query)
                short = self.client.get(REVIEW, {**query, "summary": 1}, HTTP_IF_NONE_MATCH=detail["ETag"])
                self.assertEqual(short.status_code, 200)
                tags.update([detail["ETag"], short["ETag"]])
                self.assertFalse({"fields", "researchReview", "sources", "decisions", "suggestions",
                                  "savedValues", "touchedFields"} & short.data.keys())
                self.assertTrue({"confirmed", "exempt", "canConfirm", "hasSuggestions"} <= short.data.keys())
                self.assertIs(type(short.data["profileRevision"]), int if rich else str)
                self.assertEqual(short.data["profileRevision"], detail.data["profileRevision"])
                self.assertEqual(short.data["siteRevision" if rich else "websiteRevision"], 1)
                self.assertEqual(self.client.get(REVIEW, {**query, "summary": 1},
                                                HTTP_IF_NONE_MATCH=short["ETag"]).status_code, 304)
                self.assertEqual(self.other.get(REVIEW, query, HTTP_IF_NONE_MATCH=short["ETag"]).status_code, 404)
            self.assertEqual(len(tags), 4)
            for key, value in (("researchVersion", "2"), ("researchVersion", ["2", "1"]), ("summary", "unknown")):
                self.assertEqual(self.client.get(REVIEW, {**params, key: value}).status_code, 400)
        with self.passive():
            for ver in (True, 2, "1"):
                self.post({"researchVersion": ver, **MANUAL}, "bad", 400)
                self.assertEqual(self.client.post(REVIEW, {"researchVersion": ver, "draftOnly": True,
                                 "companyId": str(company.pk)}, format="json").status_code, 400)
            self.assertEqual(VibeRaisingCompany.objects.count(), 1)

    def finish(self, company):
        view = self.review(company)
        config = OrganizationContentConfig.objects.get(organization=company.organization)
        state = first.read_state(company.organization, config)
        state["lookup"]["state"] = "running"
        first._write_state(config, state)
        request = {"intake_lookup_id": view["lookupId"], "company_id": str(company.pk),
                   "client_request_id": f"first-profile:{view['lookupId']}:0", "public_url": view["publicUrl"],
                   "website_revision": view["siteRevision"], "research_depth": "first_profile", "draft_mode": True}
        source = {"id": "page", "url": view["publicUrl"], "readAt": timezone.now().isoformat(), "title": "Our work"}
        evidence = {"schemaVersion": 1, "sources": [source, {**source, "id": "old", "url": "https://banksia.studio/Other"}],
                    "suggestions": [
                        {"id": "audience", "field": "targetAudience", "value": "Schools", "origin": "captured",
                         "sourceIds": ["page"]},
                        {"id": "keyword", "field": "seedKeywords", "value": "native garden", "origin": "inferred"},
                        {"id": "business", "field": "competitors", "value": "neighbour.au", "origin": "inferred"},
                    ]}
        run = ContentFactoryRun.objects.create(organization=company.organization, run_id=str(uuid4()),
            status="completed", workflow="startup_autofill", domain=company.organization.domain, run_request=request,
            result={"autofill": {**RESULT, "researchReview": evidence}})
        self.assertEqual(jobs.apply(company, run, timezone.now())["status"], "applied")
        return run

    def decisions(self, company, detail):
        return {"companyId": str(company.pk), "name": company.name, "researchVersion": 1, "researchReview": {
            "operationId": str(uuid4()), "siteRevision": detail["siteRevision"], "lookupId": detail["lookupId"],
            "expectedProfileRevision": detail["profileRevision"], "reviewVersion": detail["reviewVersion"],
            "decisions": [{"id": "audience", "action": "accept"},
                          {"id": "keyword", "action": "edit", "value": "indigenous plants"},
                          {"id": "business", "action": "dismiss"}],
        }}

    def test_basics_during_lookup_explicit_decisions_readback_no_ideas_or_replay(self):
        company = self.company()
        self.assertNotIn("save", self.review(company)["allowedActions"])
        self.post(self.edit(company, shortDescription="We plant native gardens.", confirmProfile=True), "basics", 200)
        old = self.edit(company, shortDescription="Stale draft.", confirmProfile=True)
        self.finish(company)
        detail = self.review(company)
        self.assertTrue(detail["confirmed"])
        self.assertEqual([row["id"] for row in detail["sources"]], ["page"])
        self.assertTrue(self.review(company, summary=1)["hasSuggestions"])
        save = self.decisions(company, detail)
        self.post(save, "choose", 200)
        with self.passive():
            self.post(save, "replay", 200)
            self.post({**save, "name": "different"}, "changed", 409)
            self.post(old, "old", 409)
            saved = self.review(company)
            self.assertEqual(saved["review"], "saved")
            self.assertGreater(saved["profileRevision"], detail["profileRevision"])
            self.assertEqual(saved["acceptedProfileRevision"], saved["profileRevision"])
            self.assertEqual(saved["decisions"], save["researchReview"]["decisions"])
            self.assertEqual(saved["savedValues"]["targetAudience"], "Schools")
            self.assertEqual(saved["savedValues"]["seedKeywords"], ["indigenous plants"])
            self.assertEqual(saved["savedValues"]["competitors"], [])
            self.assertEqual(saved["excludedCompetitors"], ["neighbour.au"])
            self.assertEqual(saved["savedValues"]["shortDescription"], "We plant native gardens.")
            self.assertFalse(set(self.read(company)["researchReview"]["suggestions"]) &
                             {"targetAudience", "seedKeywords", "competitors"})
        self.assertEqual(ContentFactoryRun.objects.count(), 1)
        self.wake.assert_not_called()

    @override_settings(ARTICLES_FREE_SETUP_RESEARCH_ENABLED=True, ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True,
                       MY_STARTUP_REVIEWED_ORDERS_ENABLED=True, MY_STARTUP_ARTICLE_BRIEFS_ENABLED=True,
                       CONTENT_FACTORY_READ_ONLY=False)
    def test_reviewed_intake_orders_one_free_batch_and_reopens_its_exact_ideas(self):
        from content_factory import website_research
        company = self.company()
        self.post(self.edit(company, shortDescription="We plant native gardens.", confirmProfile=True), "basics", 200)
        self.finish(company)
        self.post(self.decisions(company, self.review(company)), "choose", 200)
        review = self.review(company)
        self.assertIn("find_ideas", review["allowedActions"])
        self.assertIsNone(review["topicBatchRunId"])
        self.assertEqual(review["approvedValues"]["seedKeywords"], ["indigenous plants"])
        company.refresh_from_db()
        snap = website_research.dispatch_snapshot(company.organization)
        self.assertEqual(snap["accepted_profile"]["excluded_competitors"], ["neighbour.au"])

        def deliver(**kwargs):
            payload = kwargs["payload"]
            self.assertEqual(payload["accepted_profile"], snap["accepted_profile"])
            self.assertEqual(payload["requested_topic_count"], 4)
            self.assertEqual(payload["roo_points_cost"], 0)
            return ContentFactoryRun.objects.create(organization=company.organization, workflow="auto_discovery",
                domain=company.organization.domain, run_id="first-four", run_request=payload, status="completed",
                result={"options": [{"title": "School gardens", "keyword": "school gardens"}]})

        cmd = dict(researchVersion=1, companyId=str(company.pk), draftOnly=True, draftMode=True,
                   researchAction="find_ideas", operationId="ideas", siteRevision=review["siteRevision"],
                   profileRevision=review["profileRevision"])
        with (patch("content_factory.vibe_marketing_views._queue_content_factory_run", side_effect=deliver) as dispatch,
              patch("content_factory.vibe_marketing_views.charge_content_factory_topic_generation_for_user") as charge):
            for op in ("ideas", "ideas", "other-device"):
                response = self.client.post(REVIEW, {**cmd, "operationId": op}, format="json")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["topicBatchRunId"], "first-four")
                self.assertNotIn("find_ideas", response.data["allowedActions"])
            self.assertEqual(self.review(company)["topicBatchRunId"], "first-four")
            url = ROOT + "article-research/first-four/"
            receipt = self.get(url, company_id=str(company.pk))["research"]
            self.assertEqual(receipt["results"][0]["title"], "School gardens")
            self.assertTrue(receipt["results"][0]["selectableNow"])
            self.assertEqual(self.other.get(url, {"company_id": str(company.pk)}).status_code, 404)
            dispatch.assert_called_once()
            charge.assert_not_called()

    @override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=True, MY_STARTUP_ARTICLE_BRIEFS_ENABLED=True,
                       MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=True)
    def test_path_change_holds_suggested_facts_and_preserves_private_brief(self):
        from content_factory import website_research
        from content_factory.tests_article_briefs_unit import ONCE

        company = self.company()
        self.post(self.edit(company, shortDescription="We plant native gardens.", confirmProfile=True), "basics", 200)
        self.finish(company)
        decisions = self.decisions(company, self.review(company))
        decisions["researchReview"]["decisions"][1] = {"id": "keyword", "action": "accept"}
        decisions["researchReview"]["additions"] = {"seedKeywords": ["manual topic"]}
        self.post(decisions, "choose", 200)
        before = self.review(company)
        self.assertEqual(before["approvedValues"]["seedKeywords"], ["native garden", "manual topic"])
        scope = {"company_id": str(company.pk)}
        options = "application/json, application/vnd.mlai.article-options+json"
        def workspace():
            return self.client.get(ROOT + "article-workspace/", scope, HTTP_ACCEPT=options).data
        opened = workspace()
        self.assertEqual(opened["siteAddress"], before["publicUrl"])
        request = {"version": 1, "changes": {**opened["defaults"], "reader": ONCE,
                   "reviewTitle": "Garden ideas", "privateNotes": "Private reminder"}}
        response = self.client.post(ROOT + f"article-briefs/?company_id={company.pk}", request, format="json",
                                    HTTP_IDEMPOTENCY_KEY="my-brief")
        self.assertEqual(response.status_code, 201, response.data)
        brief = response.data["brief"]
        self.post({"companyId": str(company.pk), "researchVersion": 1, "name": company.name,
                   "publicUrl": "https://www.banksia.studio/New", "domain": "banksia.studio",
                   "siteRevision": before["siteRevision"], "expectedProfileRevision": before["profileRevision"]},
                  "move", 200)
        after = self.review(company)
        self.assertIsNone(after["topicBatchRunId"])
        self.assertEqual(after["savedValues"]["seedKeywords"], ["native garden", "manual topic"])
        self.assertEqual(after["approvedValues"]["seedKeywords"], ["manual topic"])
        self.assertEqual(after["approvedValues"]["targetAudience"], "")
        company.refresh_from_db()
        approved = website_research.dispatch_snapshot(company.organization)["accepted_profile"]
        self.assertEqual(approved["public_url"], after["publicUrl"])
        self.assertEqual(approved["seed_keywords"], ["manual topic"])
        self.assertEqual(approved["excluded_competitors"], ["neighbour.au"])
        self.assertEqual(after["excludedCompetitors"], ["neighbour.au"])
        updated = workspace()
        self.assertTrue(updated["needsSiteReview"])
        self.assertFalse(updated["canStartDraft"] or updated["canStartResearch"])
        self.assertNotEqual(updated["defaults"]["siteRevision"], opened["defaults"]["siteRevision"])
        url = ROOT + f"article-briefs/{brief['id']}/"
        self.assertEqual(self.get(url, **scope)["brief"], brief)
        quote = self.client.post(url + f"quote/?company_id={company.pk}",
            {"version": 1, "product": "research", "scope": {"kind": "general", "requestedTopicCount": 4,
             "market": {"country": "AU", "language": "en"}}, "expectedRevision": 1}, format="json")
        self.assertEqual(quote.status_code, 409, quote.data)
        self.assertEqual(quote.data["code"], "profile_changed")

        # No results from the new site must not trap a private brief. Only
        # explicit reconfirmation makes the held facts available again.
        config = OrganizationContentConfig.objects.get(organization=company.organization)
        state = first.read_state(company.organization, config)
        state["lookup"].update(state="failed", reason="empty_result")
        first._write_state(config, state)
        failed = self.review(company)
        self.assertIn("save", failed["allowedActions"])
        self.assertFalse(failed["approvedValues"]["targetAudience"])
        accept = self.decisions(company, failed)
        accept["researchReview"].update(decisions=[], reconfirmPrevious=True)
        self.post(accept, "confirm-existing", 200)
        recovered = self.review(company)
        self.assertEqual(recovered["approvedValues"]["targetAudience"], "Schools")
        self.assertEqual(recovered["excludedCompetitors"], ["neighbour.au"])
        self.assertFalse(recovered["requiresConfirmation"])
        self.assertFalse(workspace()["needsSiteReview"])
        self.assertEqual(self.get(url, **scope)["brief"], brief)

    def test_stale_managed_intake_never_falls_back_to_raw_profile(self):
        from content_factory import website_research

        company = self.company()
        self.post(self.edit(company, shortDescription="We plant native gardens.", confirmProfile=True), "basics", 200)
        company.refresh_from_db()
        config = OrganizationContentConfig.objects.get(organization=company.organization)
        state = first.read_state(company.organization, config)
        # Another address editor advanced the target before intake caught up.
        state["publicUrl"] = "https://www.banksia.studio/old"
        first._write_state(config, state)
        view = self.review(company)
        self.assertEqual(view["savedValues"]["shortDescription"], "We plant native gardens.")
        self.assertFalse(view["approvedValues"]["shortDescription"])
        self.assertNotIn("find_ideas", view["allowedActions"])
        with self.assertRaises(website_research.Conflict):
            website_research.dispatch_snapshot(company.organization)
        state["intakeCompanyId"] = str(uuid4())
        first._write_state(config, state)
        with self.assertRaises(website_research.Conflict):
            website_research.dispatch_snapshot(company.organization)

    def test_website_details_saves_with_the_number_its_review_shows(self):
        """Web and Mac name the review's number: a startup added lately, an older one, one with the first research."""
        profile = VibeRaisingProfile.objects.create(user=self.owner, role="founder")
        org = Organization.objects.create(name="Quince", domain="quince.studio")
        older = VibeRaisingCompany.objects.create(profile=profile, organization=org, domain=org.domain, name="Quince")
        OrganizationContentConfig.objects.create(organization=org, pillar_strategy={})
        researched = self.company({**MANUAL, "name": "Third"}, "third")
        self.post({"companyId": str(researched.pk), "name": "Third", "researchVersion": 1, "siteRevision": 0,
                   "publicUrl": "https://third.studio", "expectedProfileRevision": self.review(researched)["profileRevision"]},
                  "attach", 200)
        config = OrganizationContentConfig.objects.get(organization=researched.organization)
        for company in self.company(), older, researched:
            with self.subTest(company=company.name):
                view = self.review(company)
                typed = {"companyId": str(company.pk), "name": company.name, "targetAudience": "Schools",
                         "location": "Ballarat", "expectedProfileRevision": view["profileRevision"]}
                self.assertEqual(self.post(typed, "", 200)["location"], "Ballarat")
                saved = self.review(company)
                self.assertEqual(saved["savedValues"]["targetAudience"], "Schools")
                self.assertEqual((saved["publicUrl"], saved["siteRevision"]), (view["publicUrl"], view["siteRevision"]))
                # Somebody who still sees the earlier details is told, and nothing of theirs lands on top.
                self.post({**typed, "targetAudience": "Nobody"}, "", 409)
                again = {**typed, "targetAudience": "Schools and parks", "expectedProfileRevision": saved["profileRevision"]}
                self.post(again, "", 200)
                for wrong in ({"expectedProfileRevision": "1"}, {"expectedProfileRevision": True},
                              {"publicUrl": "https://elsewhere.studio"}, {"expectedWebsiteRevision": 1}):
                    self.post({**again, "targetAudience": "Nobody", **wrong}, "key", 400)
                self.assertEqual(self.review(company)["savedValues"]["targetAudience"], "Schools and parks")

    def test_an_approved_review_outlives_details_it_does_not_cover(self):
        company = self.company()
        self.post(self.edit(company, shortDescription="We plant native gardens.", confirmProfile=True), "basics", 200)
        self.finish(company)
        self.post(self.decisions(company, self.review(company)), "choose", 200)
        approved = self.review(company)
        self.assertEqual(approved["review"], "saved")
        self.post(self.edit(company, location="Ballarat"), "phone", 200)
        self.post({"companyId": str(company.pk), "name": company.name, "stage": "Seed",
                   "expectedProfileRevision": approved["profileRevision"]}, "", 200)
        self.assertEqual(self.review(company), approved)
        self.post(self.edit(company, targetAudience="Parks"), "facts", 200)
        self.assertEqual(self.review(company)["review"], "outdated")

    def test_path_only_edit_supersedes_old_callback_date_evidence_and_save(self):
        company = self.company()
        self.post(self.edit(company, shortDescription="We plant native gardens.", confirmProfile=True), "basics", 200)
        run = self.finish(company)
        view = self.review(company)
        self.assertTrue(view["checkedAt"])
        correction = {"companyId": str(company.pk), "researchVersion": 1, "name": company.name,
                      "publicUrl": "https://www.banksia.studio/New", "domain": "banksia.studio",
                      "siteRevision": view["siteRevision"], "expectedProfileRevision": view["profileRevision"]}
        with self.captureOnCommitCallbacks(execute=True):
            self.post(correction, "move", 200)
        self.wake.assert_called_once()
        fresh = self.review(company)
        self.assertEqual((fresh["siteRevision"], fresh["publicUrl"]), (2, correction["publicUrl"]))
        self.assertNotEqual(view["lookupId"], fresh["lookupId"])
        self.assertFalse(fresh["suggestions"] or fresh["sources"] or fresh["checkedAt"] or fresh["runId"])
        self.assertEqual(jobs.apply(company, run, timezone.now())["status"], "superseded")
        self.post(self.decisions(company, view), "old", 409)
        self.post(correction, "stale", 409)
        self.assertEqual(self.review(company), fresh)

    def test_limited_reader_listing_does_not_grant_pulse_active_selection_billing_or_management(self):
        fixture = make_p2_org()
        org, owner, company = fixture.organization, fixture.owner, fixture.company
        owner.email_verified_at = timezone.now()
        owner.save(update_fields=["email_verified_at"])
        reference = teams.issue_join_reference(user=self.person, organization=org)
        teams.request_join(user=self.person, join_reference=reference)
        request_id = teams.pending_request_ids(org)[0]
        teams.decide_request(organization=org, user=owner, request_id=request_id, decision="approve")
        scope = {"company_id": str(company.pk)}
        with self.passive():
            row = self.get(COMPANIES, via=self.other, dashboard=1)[0]
            self.assertEqual(row["role"], "member")
            self.assertFalse(row["rights"]["publish"] or row["rights"]["billing"])
            self.assertEqual(self.get(DASHBOARD, via=self.other)["dashboard"]["companies"], {})
            self.assertFalse(self.get(ROOT + "articles", via=self.other, **scope)["canDelete"])
            self.assertFalse(self.get(ROOT + "team/", via=self.other, **scope)["canManage"])
            self.get(ROOT + "journey/", via=self.other, dashboard=1, **scope)
            for url in (PULSE + "updates/", PULSE + "runs/", REVIEW):
                self.assertEqual(self.other.get(url, scope).status_code, 404)
            self.assertEqual(self.other.post(SELECT, scope, format="json").status_code, 404)
        self.assertTrue(teams.freeze_for_offboard(org, owner))
        with self.passive():
            frozen = self.get(COMPANIES, via=self.other, dashboard=1)[0]
            self.assertEqual(frozen["state"], "frozen")
            team = self.get(ROOT + "team/", via=self.other, **scope)
            self.assertFalse(team["canManage"])
            self.assertNotIn(owner.email, str(team))
            self.assertFalse(self.get(ROOT + "articles", via=self.other, **scope)["canDelete"])
            self.assertIsNone(teams.member_context(self.person, company.pk, need="write_articles"))
        self.assertFalse(VibeRaisingProfile.objects.filter(user=self.person).exists())

    def test_shared_selection_rechecks_membership_without_legacy_team_flag(self):
        company = self.company(MANUAL)
        membership.admit(company, self.person, source="manual", actor=self.owner)
        with self.settings(MY_STARTUP_TEAM_ENABLED=False):
            member = self.get(DASHBOARD, via=self.other)
            self.assertTrue(member["teamAvailable"])
            self.assertTrue(self.get(DASHBOARD)["dashboard"]["companies"][str(company.pk)]["canConfirmWebsite"])
            self.assertFalse(member["dashboard"]["companies"][str(company.pk)]["canConfirmWebsite"])
            scope = {"companyId": str(company.pk)}
            self.assertFalse(self.get(REVIEW, via=self.other, review=1, **scope)["canConfirm"])
            review = self.get(REVIEW, via=self.other, review=1, researchVersion=1, **scope)
            self.assertFalse(review["canConfirm"])
            self.assertEqual(review["allowedActions"], ["leave"])
            self.post({**scope, "researchVersion": 1, "name": company.name, "publicUrl": "https://banksia.studio",
                       "siteRevision": review["siteRevision"], "expectedProfileRevision": review["profileRevision"]},
                      "forbidden", 403, via=self.other)
            response = self.other.post(SELECT, scope, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(VibeRaisingProfile.objects.get(user=self.person).active_company_id, company.pk)
            self.assertTrue(self.get(ROOT + "team/", via=self.other, **scope)["canManage"])
            StartupMembership.objects.filter(company=company, user=self.person).update(removed_at=timezone.now())
            self.assertEqual(self.other.post(SELECT, scope, format="json").status_code, 404)
            self.assertEqual(self.other.get(ROOT + "team/", scope).status_code, 404)
            self.assertFalse(self.get(DASHBOARD, via=self.other)["dashboard"]["companies"])

    def test_replacing_a_request_at_same_count_and_revoking_reviewer(self):
        from core.models import User
        company = self.company()
        org = company.organization
        reviewer = User.objects.create_user(email="teammate@example.test", email_verified_at=timezone.now())
        next_user = User.objects.create_user(email="next@example.test", email_verified_at=timezone.now())
        membership.admit(company, reviewer, source="manual", actor=self.owner)
        browser = _client(reviewer)
        scope = {"companyId": str(company.pk)}

        def request(user):
            reference = teams.issue_join_reference(user=user, organization=org)
            caller = _client(user)
            self.assertEqual(caller.post(TEAM, {"joinReference": reference}, format="json").status_code, 202)
            self.assertEqual(caller.post(TEAM + "status/", {"joinReference": reference},
                                         format="json").data, {"status": "already_requested"})
            history, = self.get(TEAM, via=caller)["requests"]
            self.assertEqual(history["status"], "requested")
            row = self.get(DASHBOARD, via=browser)["dashboard"]["companies"][str(company.pk)]
            self.assertEqual(row["pendingRequests"], 1)
            self.assertNotIn(history["requestId"], str(row))
            self.assertNotIn(user.email, str(row))
            return history["requestId"], row["pendingRequestsVersion"]

        with self.settings(MY_STARTUP_TEAM_ENABLED=False):
            first_id, version = request(self.person)
            resolved = browser.post(f"{TEAM}{first_id}/decision/", {**scope, "decision": "decline"}, format="json")
            self.assertEqual(resolved.status_code, 200, resolved.data)
            new_id, replacement = request(next_user)
            self.assertNotEqual(version, replacement)
            self.assertNotEqual(first_id, new_id)
            approve = {**scope, "decision": "approve"}
            self.assertEqual(browser.post(f"{TEAM}{first_id}/decision/", approve, format="json").status_code, 409)
            StartupMembership.objects.filter(company=company, user=reviewer).update(removed_at=timezone.now())
            self.assertEqual(browser.post(f"{TEAM}{new_id}/decision/", approve, format="json").status_code, 404)
            self.assertEqual(self.get(DASHBOARD, via=browser)["dashboard"]["companies"], {})
            self.assertFalse(membership.has_membership(next_user, company))
            self.assertEqual(teams.pending_request_ids(org), [new_id])

    def test_pending_community_can_continue_privately_without_reading_pulse(self):
        CommunityMemberProfile.objects.create(user=self.owner, status="pending_review")
        browser = self.browser()
        with self.settings(MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=True):
            company = self.company(MANUAL)
            scope = {"companyId": str(company.pk)}
            with self.passive():
                snapshot = self.get(DASHBOARD, via=browser)["dashboard"]
                self.assertFalse(snapshot["communityAvailable"])
                row = snapshot["companies"][str(company.pk)]
                self.assertFalse(row["securityAvailable"])
                self.assertNotIn("reportingTimezone", row)
                self.assertEqual(browser.get(PULSE + "updates/", scope).status_code, 403)
                self.assertEqual(browser.get(PULSE + "bootstrap/", {"dashboard": 1}).status_code, 403)
                self.get(REVIEW, review=1, researchVersion=1, summary=1, via=browser, **scope)
        with self.settings(MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=False):
            self.assertEqual(browser.get(DASHBOARD).status_code, 403)

    def test_research_only_legacy_site_explicit_refresh_and_no_cross_schema_downgrade(self):
        company = self.company(MANUAL)
        with self.settings(MY_STARTUP_INTAKE_ENABLED=False):
            view = self.review(company)
            self.assertEqual((view["phase"], view["review"], view["publicUrl"], view["confirmed"]),
                             ("skipped", "none", "", True))
            correction = {"companyId": str(company.pk), "researchVersion": 1, "name": company.name,
                          "publicUrl": "https://www.banksia.studio/Project", "siteRevision": 0,
                          "expectedProfileRevision": view["profileRevision"]}
            self.post(correction, "attach", 200)
            self.finish(company)
            detail = self.review(company)
            self.assertIn("refresh", detail["allowedActions"])
            cmd = {"companyId": str(company.pk), "researchVersion": 1, "draftOnly": True, "draftMode": True,
                   "researchAction": "refresh", "operationId": "refresh-1", "profileRevision": detail["profileRevision"],
                   "siteRevision": detail["siteRevision"]}
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.post(REVIEW, cmd, format="json").status_code, 202)
                self.assertEqual(self.client.post(REVIEW, cmd, format="json").status_code, 202)
            self.wake.assert_called_once()
            active = self.review(company)
            self.assertEqual(active["phase"], "queued")
            self.assertNotEqual(active["lookupId"], detail["lookupId"])
            self.assertIsNone(active["checkedAt"])
            self.assertEqual(active["suggestions"], [])
            self.assertEqual(self.client.post(REVIEW, {**cmd, "operationId": "again"}, format="json").status_code, 409)
            self.assertEqual(self.client.post(REVIEW, {**cmd, "researchAction": "find_ideas"},
                                              format="json").status_code, 400)
            self.post(self.decisions(company, detail), "old", 409)
            self.assertEqual(self.review(company), active)

    def test_current_baseline_date_comes_from_local_site_identity_only(self):
        from content_factory.vibe_marketing_views import _persist_baseline_snapshot_from_payload
        from founder_tools.website_address import site_scope

        company = self.company()
        config = OrganizationContentConfig.objects.get(organization=company.organization)
        current = site_scope(config)
        self.assertEqual(current["websiteRevision"], 1)
        run = ContentFactoryRun.objects.create(organization=company.organization, run_id=str(uuid4()),
            status="completed", workflow="website_baseline", domain=company.organization.domain, run_request={})
        baseline = {"domain": current["domain"], "startup_website_scope": current}
        path = ROOT + "vibe-marketing/bootstrap/"
        for scope, visible in [(None, False), ({**current, "publicUrl": "https://banksia.studio/Older"}, False),
                               ({**current, "websiteRevision": 9}, False), (current, True)]:
            run.run_request = {"startup_website_scope": scope} if scope else {}
            _persist_baseline_snapshot_from_payload(organization=company.organization, run=run, baseline=baseline)
            with self.passive():
                task = self.get(path, view="dashboard", company_id=company.pk)
                self.assertEqual(task["websiteRevision"], 1)
                self.assertEqual(bool(task["websiteBaseline"]), visible)
                self.assertNotIn("startup_website_scope", str(task))
