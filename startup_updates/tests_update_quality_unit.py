"""Featured-startup scoring, without database access."""
from datetime import date
from types import SimpleNamespace as Obj
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.startups import views
from startup_updates import update_quality as quality

STRONG = {
    "startupOverview": "We help community nurses plan home visits and cut travel time between patients.",
    "summary": "October was our strongest month yet. We signed 3 new clinics, shipped offline visit notes and grew weekly active nurses from 140 to 212 after the Sydney pilot.",
    "highlights": "Product\n- Shipped offline visit notes so nurses can record care without signal, used on 61% of visits in week one.\n"
        "- Rebuilt route planning with live traffic, saving a measured 22 minutes per nurse per day.\n"
        "Customers\n- Signed 3 clinics in western Sydney after a four week pilot with 18 nurses.\n"
        "- Ran 9 onboarding sessions and reached a 4.6 satisfaction rating.",
    "challenges": "Hiring a second mobile engineer is taking longer than planned, which slowed the Android release by three weeks. "
        "Two pilot clinics struggled with rostering imports and needed manual help.",
    "learnings": "Clinic managers buy on rostering time saved, not on travel time, so we rewrote the demo around the roster view.",
    "next30Days": "Release the Android app to all pilot nurses, automate roster imports for the two common formats, and start a paid pilot in Melbourne.",
    "asks": "Introductions to operations leads at home care providers in Victoria, and a mobile engineer referral.",
    "metrics": {"activeUsers": "212", "customers": "7", "nps": "46"},
    "financialChart": {"revenue": 1.0, "costs": 0.7},
}
THIN = {"summary": "Busy month.", "highlights": "Worked on the product.", "metrics": {}}


class ScoreTests(SimpleTestCase):
    def test_complete_specific_update_is_eligible_and_thin_one_is_not(self):
        strong, thin = quality.score_update(STRONG), quality.score_update(THIN)
        self.assertGreaterEqual(strong["score"], 90)
        self.assertTrue(strong["eligible"])
        self.assertEqual(strong["missing"], [])
        self.assertLess(thin["score"], 15)
        self.assertFalse(thin["eligible"])
        self.assertIn("challenges", thin["missing"])
        self.assertIn("metrics that show growth", thin["missing"])

    def test_padding_and_repeated_text_earn_nothing(self):
        padded = {**THIN, "highlights": "growth " * 400}
        self.assertEqual(quality.score_update(padded)["score"], quality.score_update({**THIN, "highlights": ""})["score"])
        text = STRONG["challenges"]
        once = quality.score_update({"challenges": text})["score"]
        copied = quality.score_update({"challenges": text, "learnings": text, "next30Days": text, "asks": text})["score"]
        self.assertEqual(copied, once)
        longer = {**STRONG, "highlights": STRONG["highlights"] + " More detail about the same work." * 50}
        self.assertEqual(quality.score_update(longer)["baseScore"], quality.score_update(STRONG)["baseScore"])

    def test_missing_challenges_costs_points_and_is_named(self):
        report = quality.score_update({**STRONG, "challenges": ""})
        self.assertEqual(report["baseScore"], quality.score_update(STRONG)["baseScore"] - 15)
        self.assertEqual(report["missing"], ["challenges"])

    def test_ai_bonus_lifts_good_updates_and_cannot_rescue_thin_ones(self):
        middling = {key: STRONG[key] for key in ("summary", "highlights", "challenges", "metrics")}
        plain = quality.score_update(middling)
        own = quality.score_update(middling, memo={"_agent_provenance": {"kind": "agent_supplied"}})
        one = quality.score_update(middling, has_run=True, source_providers=["gmail", "manual_documents"])
        two = quality.score_update(middling, has_run=True, source_providers=["gmail", "xero"])
        self.assertEqual((own["writtenWith"], own["bonusPercent"]), ("own_ai", 15))
        self.assertEqual((one["writtenWith"], one["bonusPercent"]), ("mlai_ai", 10))
        self.assertEqual((two["writtenWith"], two["bonusPercent"]), ("mlai_ai", 15))
        self.assertEqual(own["score"], round(plain["baseScore"] * 1.15))
        self.assertGreater(two["score"], one["score"])
        self.assertGreater(one["score"], plain["score"])
        thin = quality.score_update(THIN, memo={"_agent_provenance": {"kind": "agent_supplied"}})
        self.assertFalse(thin["eligible"])
        self.assertLess(thin["score"], 20)

    def test_connections_without_mlai_draft_and_manual_files_earn_no_bonus(self):
        self.assertEqual(quality.written_with({}, has_run=False, source_providers=["xero"]), (None, 0))
        self.assertEqual(quality.written_with({}, has_run=True, source_providers=["manual_documents"]), (None, 0))

    def test_score_never_exceeds_one_hundred(self):
        self.assertEqual(quality.score_update(STRONG, memo={"_agent_provenance": {"kind": "agent_supplied"}})["score"], 100)

    def test_stored_update_reads_frozen_sources_then_snapshot(self):
        revision = Obj(structured_memo={"selected_input_sources": ["gmail", "linear"]}, snapshot=Obj(payload={"source_providers": []}))
        draft = Obj(published_revision=revision, current_revision=None, run_id=5)
        self.assertEqual(quality.score_draft(draft, STRONG)["writtenWith"], "mlai_ai")
        revision = Obj(structured_memo={}, snapshot=Obj(payload={"source_providers": ["slack"]}))
        draft = Obj(published_revision=None, current_revision=revision, run_id=5)
        self.assertEqual(quality.score_draft(draft, STRONG, published=False)["bonusPercent"], 10)
        self.assertEqual(quality.score_draft(Obj(current_revision=None, run_id=None), THIN, published=False)["bonusPercent"], 0)


class FeaturedPickTests(SimpleTestCase):
    def test_best_update_per_startup_strongest_first_newest_on_ties(self):
        scored = [(1, 70, "a-new"), (2, 95, "b"), (1, 88, "a-old"), (3, 59, "weak"), (4, 70, "d")]
        self.assertEqual(quality.pick_featured(scored), ["b", "a-old", "d"])
        self.assertEqual(quality.pick_featured([(1, 70, "new"), (1, 70, "old")]), ["new"])

    def test_limit(self):
        scored = [(index, 60 + index, index) for index in range(10)]
        self.assertEqual(quality.pick_featured(scored), [9, 8, 7, 6, 5, 4])

    def test_window_starts_three_reporting_months_back(self):
        self.assertEqual(quality.featured_since(date(2026, 12, 9)), date(2026, 9, 1))
        self.assertEqual(quality.featured_since(date(2027, 2, 28)), date(2026, 11, 1))


@override_settings(COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=True)
class FeaturedViewTests(SimpleTestCase):
    def test_reads_only_shared_recent_updates_and_hides_scores(self):
        rows = [Obj(organization_id=1, name="strong"), Obj(organization_id=2, name="thin"), Obj(organization_id=1, name="older")]
        payloads = {"strong": {**STRONG, "id": 1}, "thin": {**THIN, "id": 2}, "older": {**STRONG, "id": 3, "asks": ""}}
        request = APIRequestFactory().get("/")
        force_authenticate(request, Obj(pk=7, is_authenticated=True), token=Obj(pk="session"))
        with patch.object(views, "approved_updates") as lookup, patch.object(views, "community_feed_order") as order, \
                patch.object(views, "update_payload", side_effect=lambda row, **kwargs: payloads[row.name]) as payload, \
                patch.object(quality, "score_draft", side_effect=lambda row, value: quality.score_update(value)), \
                patch.object(views.timezone, "localdate", return_value=date(2026, 12, 9)):
            order.return_value.__getitem__.return_value = rows
            response = views.FeaturedView.as_view(throttle_classes=())(request)
        self.assertEqual(response.status_code, 200)
        lookup.assert_called_once_with("community", "public")
        lookup.return_value.filter.assert_called_once_with(month__gte=date(2026, 9, 1))
        self.assertEqual([item["id"] for item in response.data["updates"]], [1])
        self.assertNotIn("quality", response.data["updates"][0])
        for call in payload.call_args_list:
            self.assertEqual(call.kwargs, {"published": True, "community": True})
