"""Real private brief and historical research facades, with synthetic local records."""
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.throttles import StartupScopedThrottle
from founder_tools.services import FounderCompanyContext
from workflow_runs.models import ContentFactoryRun

from .article_briefs import article_brief_service
from .dispatch_binding import bind_dispatch_token_run
from .founder_journey_contract import _schema, _validate
from .founder_journey_testing import make_new_journey_org
from .models import PrivateArticleBrief
from .research_delivery import DELIVERY_KEY, POLICY, reviewed_discovery_inputs, settlement_action
from .research_history import freeze_delivery
from .reviewed_article import writer_fields
from .tests_article_briefs_unit import BRIEF, ONCE
from .tests_research_delivery_unit import PROFILE, SCOPE

PREFIX = "/api/v1/my-startup/"
PLAN = dict(reader_task="Grow herbs in partial shade", distinct_contribution="Movable pots for renters",
            acceptance_criteria=["Use pots only.", "No drilling."])


@override_settings(MY_STARTUP_ARTICLE_BRIEFS_ENABLED=True, MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=True)
class ResearchFlowTests(TestCase):
    def setUp(self):
        self.built = make_new_journey_org()
        self.company = self.built.company
        self.context = FounderCompanyContext(profile=self.company.profile, company=self.company,
                                             organization=self.built.organization)
        self.factory = APIRequestFactory()
        self.enterContext(patch.object(StartupScopedThrottle, "allow_request", return_value=True))

    def call(self, method, path, *, body=None, query=None, actor=None, key=None, status=200, contract=None):
        query = f"company_id={self.company.pk}" if query is None else query
        match = resolve(PREFIX + path)
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        request = getattr(self.factory, method)(PREFIX + path + "?" + query, data=body, format="json", **headers)
        force_authenticate(request, user=actor or self.built.owner)
        response = match.func(request, **match.kwargs)
        response.render()
        self.assertEqual(response.status_code, status, response.data)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        if contract:
            defs = _schema()["$defs"]
            _validate(response.data, defs[contract], defs)
        return response.data

    def create(self, *, status=201, changes=None):
        if changes is None:
            changes = {**BRIEF, "reader": ONCE, "ending": None}
        return self.call("post", "article-briefs/", key="create-one", body={"version": 1, "changes": changes},
                         status=status, contract="ArticleBriefResponseV1")["brief"]

    def test_two_devices_private_save_replay_conflict_and_discard(self):
        first = self.create()
        self.assertEqual(first, self.create(status=200))
        route = f"article-briefs/{first['id']}/"
        self.assertEqual(self.call("get", route)["brief"], first)
        self.assertEqual(self.call("get", "article-briefs", contract="ArticleBriefListV1")["briefs"], [first])
        other = make_new_journey_org()
        self.call("get", route, actor=other.owner, status=404)
        self.call("get", route, actor=other.owner, query=f"company_id={other.company.pk}", status=404)
        edit = {"version": 1, "expectedRevision": 1, "changes": {"reviewTitle": "Shady balcony"}}
        updated = self.call("patch", route, body=edit, contract="ArticleBriefResponseV1")["brief"]
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(self.create(status=200), updated)
        stale = {**edit, "changes": {"reviewTitle": "Three pots", "privateNotes": "Phone-only scratch text"}}
        problem = self.call("patch", route, body=stale, status=409, contract="ArticleBriefConflictV1")
        self.assertCountEqual(problem["differences"], [{"field": "reviewTitle"}, {"field": "privateNotes"}])
        for value in ("Three pots", "Shady balcony", "Phone-only scratch text", BRIEF["privateNotes"]):
            self.assertNotIn(value, str(problem))
        self.assertEqual(self.call("get", route)["brief"], updated)
        self.call("delete", route, body={"version": 1, "expectedRevision": 2}, contract="ArticleBriefDiscardedV1")
        self.call("patch", route, body=stale, status=410)
        self.call("post", "article-briefs/", key="create-one", body={"version": 1, "changes": {}}, status=410)
        self.assertEqual(PrivateArticleBrief.objects.get().content, {})
        self.assertFalse(ContentFactoryRun.objects.exists())

    def test_unsupported_and_conflicting_inputs_have_no_side_effects(self):
        with override_settings(MY_STARTUP_ARTICLE_BRIEFS_ENABLED=False):
            self.call("get", "article-briefs/", status=404)
        self.call("get", "article-briefs/", query="", status=400)
        self.call("get", "article-briefs/", query=f"company_id={uuid4()}&company_id={self.company.pk}", status=400)
        for data in (["private"], {"version": True, "changes": {}}, {"version": 2, "changes": {}},
                     {"version": 1, "changes": {"ownerId": "other"}}, {"version": 1, "changes": {}, "order": True}):
            self.call("post", "article-briefs/", key="bad", body=data, status=400)
        self.call("post", "article-briefs/", body={"version": 1, "changes": {}}, status=400)
        self.assertFalse(PrivateArticleBrief.objects.exists())

    def test_rolling_back_access_hides_briefs_without_erasing_acknowledged_edits(self):
        first = self.create()
        route = f"article-briefs/{first['id']}/"
        with override_settings(MY_STARTUP_ARTICLE_BRIEFS_ENABLED=False):
            self.call("get", "article-briefs/", status=404)
            self.call("get", route, status=404)
            self.call("patch", route, body={"version": 1, "expectedRevision": 1,
                                            "changes": {"reviewTitle": "Unavailable"}}, status=404)
            self.call("delete", route, body={"version": 1, "expectedRevision": 1}, status=404)
        with override_settings(MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=False):
            self.assertEqual(self.call("get", route)["brief"], first)
            self.call("patch", route, body={"version": 1, "expectedRevision": 1,
                                            "changes": {"reader": ONCE}}, status=403)
        self.assertEqual(self.call("get", route)["brief"], first)
        self.assertFalse(ContentFactoryRun.objects.exists())

    def test_receipt_waits_for_confirmed_identity_and_cannot_move_to_another_run(self):
        token = ContentFactoryRun.objects.create(
            run_id="pending-search", organization=self.context.organization, domain=self.company.domain,
            status="completed", workflow="auto_discovery",
            run_request={**reviewed_discovery_inputs(SCOPE, profile=PROFILE), "settlement_policy": POLICY,
                         "client_request_id": "pending-search"},
            result={"selection_data": {"options": []}},
        )
        pending = freeze_delivery(token, scope=SCOPE)
        self.assertFalse(pending["delivery"]["classificationFrozen"])
        token.refresh_from_db()
        self.assertNotIn(DELIVERY_KEY, token.result)
        receipt = {**pending, "delivery": {**pending["delivery"], "classificationFrozen": True}}
        token.result = {DELIVERY_KEY: receipt}
        token.save(update_fields=["result"])
        self.assertIsNone(bind_dispatch_token_run(client_request_id=token.run_id, remote_run_id="other-run"))
        token.refresh_from_db()
        self.assertEqual((token.run_id, token.result[DELIVERY_KEY]), ("pending-search", receipt))
        self.assertFalse(ContentFactoryRun.objects.filter(run_id="other-run").exists())

    def test_research_to_edited_title_keeps_actual_query_and_delivered_zero(self):
        query = "shade loving herbs"
        run = ContentFactoryRun.objects.create(
            run_id="search-one", organization=self.context.organization, domain=self.company.domain,
            status="awaiting_confirmation", workflow="auto_discovery",
            run_request={**reviewed_discovery_inputs(SCOPE, profile=PROFILE), "settlement_policy": POLICY},
            result={},
        )
        checked = timezone.now()
        run.result = {"selection_data": {"options": [{
            "keyword": query, "suggested_title": "Three herbs to grow in pots", "private": "do not expose",
            "search_volume_evidence": {"country": "AU", "language": "en", "query": query,
                "volume": 0, "source": "dataforseo_labs", "unit": "searches_per_month",
                "checked_at": checked.isoformat(), "monthly_searches": []},
        }]}}
        run.save(update_fields=["result"])
        route = "article-research/search-one/"
        self.assertIsNone(self.call("get", route)["research"]["delivery"])
        self.assertEqual(freeze_delivery(run, scope=SCOPE)["delivery"]["qualifying"], 1)
        payload = self.call("get", route, contract="ArticleResearchResponseV1")["research"]
        self.assertNotIn("do not expose", str(payload))
        self.assertEqual(settlement_action(payload["delivery"]), "retained")
        row = payload["results"][0]
        self.assertEqual(row["observation"]["value"], 0)
        choice = {key: row[key] for key in ("candidateId", "runId", "resultRevision")}
        saved = self.create(changes={**BRIEF, "selection": choice, "reader": ONCE, "ending": None})
        service = article_brief_service(self.context, self.built.owner)
        reviewed = service.resolve_review(saved["id"], 1)
        output = writer_fields(reviewed, strategy={}, **PLAN)
        self.assertEqual((output["topic"], output["target_keyword"]), (BRIEF["reviewTitle"], query))
        self.assertEqual(output["source_run_id"], run.run_id)
        self.assertNotIn(BRIEF["privateNotes"], str(output))
        self.assertEqual(output["reviewed_instructions"]["notes"], BRIEF["writerNotes"])
        self.assertIsNone(output["editorial_brief"])
        self.assertEqual(ContentFactoryRun.objects.count(), 1)
        self.call("get", "article-research/unknown/", status=404)
        other = make_new_journey_org()
        self.call("get", route, actor=other.owner, query=f"company_id={other.company.pk}", status=404)
