"""Exercise the authenticated routes with real versioned requests and a local worker double."""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from community_chat.throttles import StartupScopedThrottle
from rest_framework.test import APIRequestFactory
from roo.models import Ledger
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun

from .dispatch_models import ContentFactoryDispatchOutbox as Outbox
from .dispatch_outbox import process_dispatch_outbox
from .founder_journey_testing import make_new_journey_org
from .reviewed_lifecycle import settle_reviewed_research
from .tests_article_briefs_unit import ONCE
from . import tests_research_flow as flow
from .tests_reviewed_orders import CUSTOM, SETTINGS


@override_settings(**SETTINGS)
class ReviewedApiCase(TestCase):
    """A founder with one saved idea and 30 points, and a worker double that takes every order."""
    call = flow.ResearchFlowTests.call

    def setUp(self):
        self.factory = APIRequestFactory()
        self.built = make_new_journey_org()
        self.company = self.built.company
        self.built.organization.seed_keywords = ["balcony gardening"]
        self.built.organization.save(update_fields=["seed_keywords"])
        self.enterContext(patch.object(StartupScopedThrottle, "allow_request", return_value=True))
        self.enterContext(patch("content_factory.vibe_marketing_views._lookup_content_factory_dispatch_by_key",
                                return_value=("not_received", {})))
        self.worker = self.enterContext(patch("integrations.http_client.post",
            return_value=SimpleNamespace(status_code=202, json=lambda: {"run_id": "worker-1", "status": "queued"})))
        PointsService.credit_purchased_topup(user=self.built.owner, delta=30, description="Example",
                                            idempotency_key="test-fund")
        self.workspace = self.open()
        self.brief = self.call("post", "article-briefs/", key="create", status=201, body={
            "version": 1, "changes": {**self.workspace["defaults"], "reader": ONCE, "reviewTitle": "Herbs in shade",
                                      "privateNotes": "Private words"}}, contract="ArticleBriefResponseV1")["brief"]
        self.path = f"article-briefs/{self.brief['id']}/"
        self.read = "article-requests/one/"

    def open(self):
        return self.call("get", "article-workspace/", contract="ReviewedWorkspaceV1")


class ReviewedApiTests(ReviewedApiCase):
    def test_paused_orders_preserve_private_work_and_history_for_options_clients(self):
        self.factory.defaults["HTTP_ACCEPT"] = "application/json, application/vnd.mlai.article-options+json"
        with patch("content_factory.service_capabilities.reviewed_start_enabled", return_value=False):
            workspace = self.open()
        self.assertTrue(workspace["canResearch"])
        self.assertFalse(workspace["canStartDraft"])
        self.assertFalse(workspace["canStartResearch"])
        self.assertEqual(workspace["briefs"][0]["id"], self.brief["id"])
        self.assertNotIn("points", workspace["researchHint"])

    def test_opening_the_articles_page_holds_and_changes_nothing(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        for accept in ("application/json", "application/json, application/vnd.mlai.article-options+json"):
            self.factory.defaults["HTTP_ACCEPT"] = accept
            with CaptureQueriesContext(connection) as page:
                self.assertEqual(self.open()["briefs"][0]["id"], self.brief["id"])
            self.assertGreater(len(page), 0)
            for query in page:
                self.assertNotRegex(query["sql"], r"^(INSERT|UPDATE|DELETE)|FOR (NO KEY )?UPDATE")

    def test_the_next_article_starts_with_the_same_reader(self):
        self.assertEqual(self.open()["defaults"]["reader"], ONCE)
        named = {"mode": "article_only", "description": "Balcony gardeners"}
        self.call("patch", self.path, body={"version": 1, "expectedRevision": 1, "changes": {"reader": named}},
                  contract="ArticleBriefResponseV1")
        self.assertEqual(self.open()["defaults"]["reader"], named)

    def test_a_first_article_starts_with_the_customer_in_the_profile(self):
        from .models import PrivateArticleBrief
        from startup_updates.models import StartupProfile
        other = make_new_journey_org()
        query = f"company_id={other.company.pk}"
        StartupProfile.objects.filter(organization=other.organization).delete()
        nobody = self.call("get", "article-workspace/", actor=other.owner, query=query, contract="ReviewedWorkspaceV1")
        self.assertNotIn("reader", nobody["defaults"])
        StartupProfile.objects.create(organization=other.organization, target_audience="Renters with a balcony")
        known = self.call("get", "article-workspace/", actor=other.owner, query=query, contract="ReviewedWorkspaceV1")
        self.assertEqual(known["defaults"]["reader"],
                         {"mode": "article_only", "description": "Renters with a balcony"})
        self.assertEqual(known["readers"], [])
        self.assertFalse(PrivateArticleBrief.objects.filter(owner=other.owner).exists())

    def test_an_approved_reader_stays_the_choice(self):
        from .tests_editorial_catalog_unit import approved_catalog
        config = self.built.config
        config.refresh_from_db()
        config.pillar_strategy = {**config.pillar_strategy, **approved_catalog()}
        config.save(update_fields=["pillar_strategy"])
        workspace = self.open()
        self.assertTrue(workspace["readers"])
        self.assertNotEqual(workspace["defaults"].get("reader"), ONCE)

    def test_snapshot_filters_old_site_and_requires_review_before_reuse(self):
        from .reviewed_inputs import _profile
        org = self.company.organization
        session = SimpleNamespace(_context=SimpleNamespace(organization=org),
                                  company_name=self.company.name, _config=None, rows=lambda rows: rows)
        website = SimpleNamespace(current=lambda *_: {"requiresConfirmation": ["competitors"]},
                                  snapshot=lambda *_: {"accepted_profile_revision": 3, "accepted_profile": {
                                      "public_url": "https://example.org/new", "company_context": "",
                                      "competitors": [], "seed_keywords": ["approved"]}})
        with patch.dict("sys.modules", {"content_factory.website_research": website}):
            changed = _profile(session)
            self.assertTrue(changed["blocked"])
            self.assertEqual(changed["companyContext"], "")
            self.assertEqual(changed["competitors"], [])
            self.assertEqual(changed["seedKeywords"], ["approved"])
            website.current = lambda *_: {}
            original = _profile(session)
            self.assertNotEqual(changed["siteRevision"], original["siteRevision"])
            self.assertNotEqual(changed["acceptedProfileRevision"], original["acceptedProfileRevision"])

    def test_site_required_for_writing_does_not_hide_research_or_receipts(self):
        from .article_briefs import BriefError
        self.factory.defaults["HTTP_ACCEPT"] = "application/json, application/vnd.mlai.article-options+json"
        with patch("content_factory.reviewed_orders.require_site_for_writing",
                   side_effect=BriefError(409, "website_not_connected", "Connect your site.")):
            workspace = self.open()
        self.assertFalse(workspace["canStartDraft"])
        self.assertEqual(workspace["draftSiteIssue"], "website_not_connected")
        self.assertTrue(workspace["canStartResearch"])
        self.assertIn("receipts", workspace)

    def review(self, product="research"):
        data = {"version": 1, "product": product, "scope": CUSTOM if product == "research" else None,
                "expectedRevision": 1}
        quote = self.call("post", self.path + "quote/", body=data, contract="ReviewedQuoteResponseV1")["quote"]
        self.assertTrue(quote["allowed"], quote)
        return {**data, "quoteId": quote["quoteId"], "clientRequestId": "one"}

    def place(self, data):
        return self.call("post", self.path + "order/", key="one", body=data,
                         contract="ReviewedReceiptResponseV1")["receipt"]

    def test_previews_do_not_spend_and_commands_require_one_scope_and_one_key(self):
        body = self.review()
        for key in (None, "two"):
            self.call("post", self.path + "order/", body=body, key=key, status=400)
        self.call("post", self.path + "order/", body={**body, "unreviewed": "change"}, key="one", status=400)
        self.call("post", self.path + "order/", body=body, key="one", status=400,
                  query=f"company_id={self.company.pk}&company_id={self.company.pk}")
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
        self.assertFalse(Outbox.objects.exists())
        self.worker.assert_not_called()

    def test_unknown_acknowledgement_then_rollback_reuses_private_receipt(self):
        body = self.review("article")
        first = self.place(body)
        self.assertEqual(first["clientRequestId"], "one")
        self.assertEqual(self.open()["receipts"][0]["clientRequestId"], "one")
        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False):
            self.assertEqual(self.place(body)["clientRequestId"], "one")
            self.assertFalse(self.open()["enabled"])
        with override_settings(MY_STARTUP_ARTICLE_BRIEFS_ENABLED=False):
            self.call("get", "article-workspace/", status=404)
            got = self.call("get", self.read, contract="ReviewedReceiptResponseV1")
            self.assertEqual(got["receipt"]["briefId"], self.brief["id"])
            self.assertNotIn("Private words", str(got))
        other = make_new_journey_org()
        self.call("get", self.read, actor=other.owner, status=404)
        self.call("get", self.read, actor=other.owner, query=f"company_id={other.company.pk}", status=404)
        self.assertEqual(Outbox.objects.count(), 1)
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)

    def test_stale_saved_brief_requires_review_again(self):
        body = self.review()
        self.call("patch", self.path, body={"version": 1, "expectedRevision": 1,
                                            "changes": {"reviewTitle": "Changed headline"}})
        self.call("post", self.path + "order/", body=body, key="one", status=409)
        self.assertFalse(Outbox.objects.exists())
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    def test_results_library_and_feedback_keep_original_identity(self):
        self.place(self.review())
        process_dispatch_outbox(only_id=Outbox.objects.get().pk)
        run = ContentFactoryRun.objects.get(run_id="worker-1")
        run.status = "completed"
        run.result = {**(run.result or {}), "selection_data": {"options": [
            {"keyword": "shade herbs", "suggested_title": "Herbs in shade", "in_scope": True,
             "search_volume_evidence": {"country": "AU", "language": "en", "query": "shade herbs", "volume": 0,
                 "source": "dataforseo_labs", "unit": "searches_per_month", "checked_at": timezone.now().isoformat(),
                 "monthly_searches": []}}]}}
        run.save()
        settle_reviewed_research(run)
        receipt = self.call("get", self.read, contract="ReviewedReceiptResponseV1")["receipt"]
        self.assertEqual(receipt["state"], "partial")
        path = f"article-research/{run.run_id}/"
        result = self.call("get", path, contract="ArticleResearchResponseV1")["research"]["results"][0]
        self.assertEqual(result["query"], "shade herbs")
        self.call("post", "article-library/", body={"version": 1, "query": "herbs", "page": 1},
                  contract="ReviewedLibraryResponseV1")
        for dismiss in (True, False):
            self.call("post", path + "feedback/", status=204, body={"version": 1, "dismiss": dismiss,
                      "candidateId": result["candidateId"], "resultRevision": result["resultRevision"]})
        self.open()
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)

    @override_settings(MY_STARTUP_TEAM_ENABLED=True)
    def test_invited_writer_never_reads_the_founder_brief_search_or_free_grant(self):
        from core.models import User
        from founder_tools import startup_team
        other = User.objects.create_user(email="invited-writer@example.test")
        config = self.built.config
        config.refresh_from_db()
        config.pillar_strategy[startup_team.KEY] = {
            "version": 1, "owner_user_id": self.built.owner.pk, "frozen": False,
            "members": [{"user_id": other.pk, "state": "active", "rights": {}}],
        }
        config.save(update_fields=["pillar_strategy"])
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True):
            visible = self.call("get", "article-workspace/", actor=other, contract="ReviewedWorkspaceV1")
            self.assertEqual(visible["briefs"], [])
            self.assertFalse(visible["firstDraftFree"])
            self.assertFalse(visible["canResearch"])
            self.assertFalse(visible["canUseOneOff"])
            self.assertNotIn("reader", visible["defaults"])
            self.assertIsNone(visible["firstSuggestion"])
        self.call("get", self.path, actor=other, status=404)
        with override_settings(MY_STARTUP_ARTICLE_BRIEFS_ENABLED=False):
            self.call("get", "article-workspace/", actor=other, status=404)
        config.pillar_strategy[startup_team.KEY]["members"] = []
        config.save(update_fields=["pillar_strategy"])
        self.call("get", "article-workspace/", actor=other, status=404)

    @override_settings(ARTICLES_FIRST_ARTICLE_CARD_ENABLED=True)
    def test_first_suggestion_can_be_resolved_without_charging_or_saving_on_read(self):
        from .models import PrivateArticleBrief
        other = make_new_journey_org()
        query = f"company_id={other.company.pk}"
        visible = self.call("get", "article-workspace/", actor=other.owner, query=query, contract="ReviewedWorkspaceV1")
        self.assertFalse(PrivateArticleBrief.objects.filter(owner=other.owner).exists())
        suggestion = visible["firstSuggestion"]
        self.assertTrue(suggestion)
        created = self.call("post", "article-briefs/", actor=other.owner, query=query, status=201, key="guided",
                            body={"version": 1, "changes": suggestion}, contract="ArticleBriefResponseV1")["brief"]
        self.assertEqual(created["selection"]["candidateId"], suggestion["selection"]["candidateId"])
        self.assertEqual(created["reviewTitle"], suggestion["reviewTitle"])
        self.assertFalse(Outbox.objects.exists())
        self.worker.assert_not_called()
