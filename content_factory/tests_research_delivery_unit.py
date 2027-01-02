"""Prospective topic delivery and history. All data and ORM seams are synthetic."""

from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from .research_delivery import (
    DELIVERY_KEY, POLICY, classify_delivery, reviewed_discovery_inputs, settlement_action, visible_results,
)


AT = datetime.fromisoformat("2026-12-02T10:07:00+11:00")
MARKET = {"country": "AU", "language": "en"}
SCOPE = {"kind": "general", "market": MARKET, "requestedTopicCount": 4}
PROFILE = {"acceptedProfileRevision": 7, "siteRevision": 3, "seedKeywords": [], "competitors": [],
           "excludedCompetitors": ["omitted.example"], "companyContext": "Growing herbs in pots"}
PHRASE = "shade loving herbs"


def idea(identifier, query=PHRASE, *, value=0, **changes):
    return {
        "runId": "search-1", "candidateId": identifier, "resultRevision": 1,
        "query": query, "title": "A herb garden for a balcony with little sun",
        "origin": "discovery", "selectableAtDelivery": True,
        "observation": {
            "kind": "estimate", "reportedByProvider": True, "provider": "Example search provider",
            "metric": "estimated_monthly_searches", "value": value,
            "period": {"start": "2026-10-01", "end": "2026-11-30"},
            "market": dict(MARKET), "checkedAt": "2026-12-02T10:06:00+11:00", "freshness": "current",
        }, **changes,
    }


def classify(rows, *, previous=(), scope=SCOPE):
    return classify_delivery(run_id="search-1", results=rows, classified_at=AT, scope=scope, previous_results=previous)


class DeliveryTests(unittest.TestCase):
    def test_partial_contract_includes_zero_but_not_fallback_or_carryover(self):
        rows = [
            idea("one", value=90), idea("two", "herbs on a south facing balcony Melbourne"),
            idea("three", "balcony planter sizes", origin="seed_fallback", observation=None),
            idea("four", "balcony herbs in pots", origin="carryover"),
        ]
        snapshot = classify(rows)
        self.assertEqual(snapshot["delivery"], {
            "state": "partial", "requested": 4, "qualifying": 2, "suggestions": 1, "carryovers": 1,
            "classifiedAt": AT.isoformat(), "policy": POLICY, "classificationFrozen": True,
        })
        self.assertEqual([r["reason"] for r in snapshot["results"]], [
            "new_in_scope", "reported_zero", "suggestion_without_evidence", "previously_delivered",
        ])
        self.assertEqual(settlement_action(snapshot["delivery"]), "retained")
        self.assertEqual(settlement_action(classify([rows[1]])["delivery"]), "retained")
        rows[0]["observation"]["market"]["country"] = "NZ"
        self.assertEqual(snapshot["results"][0]["observation"]["market"], MARKET)

    def test_wrong_or_unverified_observation_never_qualifies(self):
        for change in (
            {"query": "sunny gardens"}, {"kind": "observed", "metric": "site_clicks"}, {"provider": ""},
            {"market": {**MARKET, "country": "NZ"}}, {"market": {**MARKET, "language": "ja"}},
            {"market": {**MARKET, "city": "Sydney"}}, {"checkedAt": "2027-01-01T00:00:00Z"},
            {"checkedAt": "2026-12-02T10:00:00"}, {"freshness": "stale"}, {"reportedByProvider": False},
            {"period": {"start": "2026-11-01", "end": "2026-10-01"}}, {"value": False}, {"value": -1},
        ):
            with self.subTest(change=change):
                row = idea("one", qualifiesAtDelivery=True)
                row["observation"].update(change)
                receipt = classify([row])
                self.assertEqual(settlement_action(receipt["delivery"]), "refund_pending")
                self.assertFalse(receipt["results"][0]["qualifiesAtDelivery"])
        row = idea("one")
        other_period = {"start": "2026-09-01", "end": "2026-09-30"}
        result = classify([row], scope={**SCOPE, "period": other_period})
        self.assertEqual(result["results"][0]["reason"], "wrong_period")

    def test_empty_and_free_attempts_are_finite_and_unknown_never_settles(self):
        for rows in ([], [idea("one", observation=None)], [idea("one", selectableAtDelivery=False)],
                     [idea("one", inScope=False)], [idea("one", origin="carryover")]):
            receipt = classify(rows)["delivery"]
            self.assertEqual(settlement_action(receipt), "refund_pending")
            for attempt in (1, 2, 3):       # A free search stays free until one finds something new.
                self.assertEqual(settlement_action(receipt, free_attempt=attempt), "rerun_available")
            with self.assertRaises(ValueError):
                settlement_action(receipt, free_attempt=0)
        self.assertEqual(classify([idea("one", observation=None)])["delivery"]["state"], "suggestions_only")
        for incomplete in (None, {}, [None], [idea("one", runId="other")], [idea("one")] * 2):
            receipt = classify(incomplete)["delivery"]
            self.assertIsNone(receipt["qualifying"])
            self.assertEqual(settlement_action(receipt), "pending")
            self.assertEqual(settlement_action(receipt, free_attempt=1), "pending")
        with self.assertRaises(ValueError):
            classify([], scope={**SCOPE, "kind": "new_theme"})

    def test_dedup_preserves_the_measured_option_and_every_saved_id(self):
        rows = [idea("first", "kayaks for hire in Sydney", observation=None), idea("second", "Sydney kayak hire")]
        receipt = classify(rows)
        self.assertEqual(receipt["delivery"]["qualifying"], 1)
        self.assertEqual(len(receipt["results"]), 2)
        self.assertEqual(visible_results(receipt["results"])[0]["candidateId"], "second")
        self.assertEqual(visible_results(receipt["results"], selected_id="first")[0]["candidateId"], "first")
        self.assertEqual(classify(rows, previous=[idea("old", "Sydney kayak hire")])["delivery"]["qualifying"], 0)
        other = idea("old", "Sydney kayak hire")
        other["observation"]["market"]["country"] = "NZ"
        self.assertEqual(classify(rows, previous=[other])["delivery"]["qualifying"], 1)

    def test_same_headline_preserves_intent_language_reader_and_place(self):
        for left, right in (("Sydney kayak hire", "Melbourne kayak hire"), ("savings for students", "savings for parents"),
                            ("from Tokyo to Sydney", "from Sydney to Tokyo"), ("trips to 東京", "trips to 大阪"),
                            ("study for grade A", "study for grade B"), ("grade A", "grade")):
            with self.subTest(left=left, right=right):
                self.assertEqual(len(visible_results([idea("a", left), idea("b", right)])), 2)
        for changes in ({"readerId": "reader-2"}, {"market": {**MARKET, "language": "ja"}},
                        {"market": {**MARKET, "country": "NZ"}}):
            self.assertEqual(len(visible_results([idea("a"), idea("b", **changes)])), 2)
        self.assertEqual(len(visible_results([idea("a", "AI tool"), idea("b", "artificial intelligence tools")])), 1)
        self.assertEqual(len(visible_results([idea("a", "kayak hire"), idea("b", "kayak rental", title="Kayak hire")])), 1)

    def test_reviewed_profile_is_the_only_source_and_scoped_queries_stay_narrow(self):
        general = reviewed_discovery_inputs(SCOPE, profile=PROFILE)
        self.assertEqual(general["reviewed_research"]["seed_keywords"], [])
        self.assertEqual(general["reviewed_research"]["competitors"], [])
        profile = {**PROFILE, "seedKeywords": ["other"], "competitors": ["Omitted.example", "kept.example"]}
        general = reviewed_discovery_inputs(SCOPE, profile=profile)
        self.assertEqual(general["reviewed_research"]["competitors"], ["kept.example"])
        custom = reviewed_discovery_inputs({**SCOPE, "kind": "custom", "seed": PHRASE, "context": "Pots only."},
                                          profile=profile, audience={"id": "reader-1"}, catalog_version=9)
        self.assertEqual(custom["custom_topic_context"], "Pots only.")
        self.assertEqual(custom["preferred_audience_id"], "reader-1")
        self.assertEqual(custom["expected_editorial_catalog_version"], 9)
        theme = reviewed_discovery_inputs({**SCOPE, "kind": "saved_theme", "themeSlug": "pots"}, profile=profile,
                                         theme={"slug": "pots", "keyword": PHRASE, "name": "Growing in pots"})
        self.assertNotIn("custom_topic_keyword", theme)
        for row in (custom, theme):
            self.assertEqual(row["requested_topic_count"], 4)
            self.assertEqual(row["reviewed_research"]["competitors"], [])
            self.assertEqual(row["reviewed_research"]["seed_keywords"], [PHRASE])
            self.assertEqual(row["reviewed_research"]["excluded_competitors"], ["omitted.example"])
        with self.assertRaises(ValueError):
            reviewed_discovery_inputs({**SCOPE, "kind": "new_theme"}, profile=profile)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        from . import research_history as history
        self.h = history
        self.org = SimpleNamespace(pk=42, domain="herbs.example")
        self.context = SimpleNamespace(organization=self.org)
        self.option = {
            "keyword": PHRASE, "suggested_title": "Three plants to try", "volume": 500,
            "difficulty": 50, "origin": "seed", "private": "not shared",
            "search_volume_evidence": {
                "source": "dataforseo_labs", "unit": "searches_per_month", "query": PHRASE,
                "country": "AU", "language": "en", "checked_at": "2026-12-02T10:06:00+11:00",
                "volume": 0, "monthly_searches": [{"year": 2026, "month": 11, "search_volume": 0}],
            },
        }
        self.run = SimpleNamespace(
            pk=9, run_id="search-1", organization_id=42, workflow="auto_discovery",
            run_request={**reviewed_discovery_inputs(SCOPE, profile=PROFILE), "settlement_policy": POLICY},
            status="awaiting_confirmation", result={"selection_data": {"options": [self.option]}},
            created_at=AT - timedelta(minutes=2), save=Mock(),
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.objects = stack.enter_context(patch.object(history.ContentFactoryRun, "objects"))
        self.rows = MagicMock()
        self.objects.filter.return_value = self.rows
        self.rows.filter.return_value = self.rows
        self.rows.first.return_value = self.run
        self.rows.exists.return_value = True
        self.rows.select_for_update.return_value.get.return_value = self.run
        stack.enter_context(patch.object(history, "research_config", return_value=None))
        stack.enter_context(patch.object(history, "being_written", return_value=[]))
        stack.enter_context(patch.object(history, "build_topic_coverage_memory", return_value={}))
        self.match = stack.enter_context(patch.object(history, "match_covered_topic", return_value=None))
        self.declined = stack.enter_context(patch.object(history.TopicFeedback, "objects"))
        stack.enter_context(patch.object(history.ResearchedKeyword, "objects"))
        stack.enter_context(patch.object(history.transaction, "atomic", return_value=nullcontext()))
        stack.enter_context(patch.object(history.Organization, "objects")).select_for_update.return_value.get.return_value = self.org
        stack.enter_context(patch.object(history.timezone, "now", return_value=AT))

    def test_persist_once_then_reopen_by_original_id_after_dismissal_and_coverage(self):
        receipt = self.h.freeze_delivery(self.run, scope=SCOPE)
        self.assertEqual(receipt["delivery"]["qualifying"], 1)
        self.assertIn(DELIVERY_KEY, self.run.result)
        choice = {"candidateId": "topic:run:search-1:shade-loving-herbs", "runId": "search-1", "resultRevision": 1}
        self.option.update(keyword="changed after delivery", suggested_title="Different title")
        self.assertEqual(self.h.resolve_selection(self.context, choice),
                         {**choice, "query": PHRASE, "originalTitle": "Three plants to try"})
        self.assertIsNone(self.h.resolve_selection(self.context, {**choice, "resultRevision": 2}))
        self.declined.filter.return_value.values_list.return_value = [PHRASE]
        self.assertIsNone(self.h.resolve_selection(self.context, choice))
        self.declined.filter.return_value.values_list.return_value = []
        self.match.return_value = SimpleNamespace(reason="written_article")
        opened = self.h.research_run(self.context, "search-1")
        self.assertFalse(opened["results"][0]["selectableNow"])
        self.assertEqual(opened["results"][0]["reason"], "already_covered")
        self.assertTrue(opened["results"][0]["qualifiesAtDelivery"])
        self.assertEqual(opened["results"][0]["observation"]["value"], 0)
        self.assertEqual(self.h.freeze_delivery(self.run, scope=SCOPE), receipt)
        self.run.save.assert_called_once()
        self.rows.filter.assert_any_call(run_id="search-1")
        self.objects.filter.assert_called_with(organization=self.org, domain=self.org.domain,
                                               workflow__in=self.h.DISCOVERY_WORKFLOWS)

    def test_reopening_older_run_uses_its_own_options_and_never_relabels_a_previous_search(self):
        first = self.h.freeze_delivery(self.run, scope=SCOPE)
        other = SimpleNamespace(pk=10, run_id="search-2", organization_id=42, workflow="auto_discovery",
                                run_request=self.run.run_request, result={"options": [self.option]},
                                status="completed", created_at=self.run.created_at, save=Mock())
        self.rows.select_for_update.return_value.get.return_value = other
        self.rows.exclude.return_value.only.return_value.iterator.return_value = [self.run]
        second = self.h.freeze_delivery(other, scope=SCOPE)
        self.assertEqual(second["delivery"]["qualifying"], 0)
        self.assertEqual(second["results"][0]["reason"], "previously_delivered")
        reopened = self.h.research_run(self.context, "search-1")
        self.assertEqual(reopened["delivery"], first["delivery"])
        self.assertEqual(reopened["results"][0]["candidateId"], first["results"][0]["candidateId"])

    def test_scoped_search_requires_matching_seed_or_worker_relevance_check(self):
        scope = {**SCOPE, "kind": "custom", "seed": "herbs in pots"}
        self.run.run_request = {**reviewed_discovery_inputs(scope, profile=PROFILE), "settlement_policy": POLICY}
        receipt = self.h.freeze_delivery(self.run, scope=scope)
        self.assertFalse(receipt["results"][0]["qualifiesAtDelivery"])
        self.assertEqual(receipt["results"][0]["reason"], "out_of_scope")

    def test_legacy_read_does_not_classify_charge_share_private_fields_or_borrow_metrics(self):
        self.run.run_request = {}
        self.option.pop("search_volume_evidence")
        opened = self.h.research_run(self.context, "search-1")
        option = opened["results"][0]
        self.assertIsNone(opened["delivery"])
        self.assertIsNone(option["difficulty"])
        self.assertIsNone(option["observation"]["value"])
        self.assertIsNone(option["qualifiesAtDelivery"])
        self.assertNotIn("private", option)
        self.assertNotIn("market", option)
        self.assertNotIn("inScope", option)
        selection = {key: option[key] for key in ("runId", "candidateId", "resultRevision")}
        self.assertIsNotNone(self.h.resolve_selection(self.context, selection))
        self.option["suggested_title"] = "Another title"
        self.assertIsNone(self.h.resolve_selection(self.context, selection))
        self.run.save.assert_not_called()
        self.rows.exists.return_value = False
        self.assertEqual(self.h.research_run(self.context, "search-1")["state"], "retired")
        self.rows.first.return_value = None
        self.assertIsNone(self.h.research_run(self.context, "search-1"))

    def test_no_unconfirmed_scheduled_historical_or_repriced_receipt(self):
        self.assertEqual(self.h.research_run(self.context, self.run.run_id)["state"], "unresolved")
        self.run.status = "running"
        self.assertFalse(self.h.freeze_delivery(self.run, scope=SCOPE)["delivery"]["classificationFrozen"])
        self.run.status = "completed"
        self.run.result = {}
        self.assertFalse(self.h.freeze_delivery(self.run, scope=SCOPE)["delivery"]["classificationFrozen"])
        with self.assertRaises(ValueError):
            self.h.freeze_delivery(self.run, scope={**SCOPE, "requestedTopicCount": 8})
        self.run.run_request["request_source"] = "mlai_backend_scheduler"
        with self.assertRaises(ValueError):
            self.h.freeze_delivery(self.run, scope=SCOPE)
        self.run.run_request.pop("request_source")
        self.run.run_request.pop("settlement_policy")
        with self.assertRaises(ValueError):
            self.h.freeze_delivery(self.run, scope=SCOPE)
        self.run.save.assert_not_called()
