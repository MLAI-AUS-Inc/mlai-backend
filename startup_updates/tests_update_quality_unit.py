"""Featured-startup scoring, without database access."""
from datetime import date
import json
from types import SimpleNamespace as Obj
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.startups import quality as stored
from community_chat.startups import views
from startup_updates import update_quality as quality
from startup_updates import update_quality_model as judge_model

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
        labels = [item["label"] for item in thin["missing"]]
        self.assertIn("challenges", labels)
        self.assertIn("metrics that show growth", labels)
        self.assertEqual((strong["grade"], thin["grade"]), ("S", "C"))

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
        self.assertEqual(report["missing"], [{"section": "challenges", "label": "challenges"}])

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


TOP = {key: 4 for key in quality.MARK_KEYS}
LOW = {key: 1 for key in quality.MARK_KEYS}


class GradeTests(SimpleTestCase):
    def test_grade_boundaries(self):
        self.assertEqual([quality.grade_for(score)[0] for score in (100, 85, 84, 70, 69, 50, 49, 0)],
            ["S", "S", "A", "A", "B", "B", "C", "C"])

    def test_model_marks_are_sixty_per_cent_of_the_score(self):
        rubric = quality.score_update(STRONG)["rubricScore"]
        low = quality.score_update(STRONG, marks=LOW)
        self.assertEqual(low["modelScore"], 25)
        self.assertAlmostEqual(low["score"], 25 * 0.6 + rubric * 0.4, delta=1)
        self.assertEqual(low["judgedBy"], "model")
        self.assertEqual(quality.score_update(STRONG, marks=TOP)["grade"], "S")

    def test_unusable_marks_fall_back_to_the_rubric(self):
        plain = quality.score_update(STRONG)
        for marks in (None, {}, {**TOP, "growth": 9}, {**TOP, "growth": True}, {**TOP, "growth": "4"}, "4"):
            report = quality.score_update(STRONG, marks=marks)
            self.assertEqual((report["score"], report["judgedBy"]), (plain["score"], "rubric"))

    def test_a_nearly_empty_update_cannot_be_featured_whatever_the_model_says(self):
        report = quality.score_update(THIN, marks=TOP, memo={"_agent_provenance": {"kind": "agent_supplied"}})
        self.assertLess(report["rubricScore"], quality.RUBRIC_FLOOR)
        self.assertFalse(report["eligible"])

    def test_founder_feedback_names_gaps_tip_benefits_and_the_ai_lift(self):
        feedback = quality.founder_feedback(quality.score_update({**STRONG, "challenges": "", "asks": ""}), tip="Say what slowed you down.")
        self.assertEqual(feedback["suggestions"][0], {"section": None, "text": "Say what slowed you down."})
        self.assertEqual([item["section"] for item in feedback["suggestions"]], [None, "challenges", "asks", "sources"])
        self.assertEqual(len(feedback["benefits"]), 4)
        self.assertEqual([item["grade"] for item in feedback["grades"]], ["S", "A", "B", "C"])
        self.assertIsNone(feedback["standing"])
        own = quality.founder_feedback(quality.score_update(STRONG, memo={"_agent_provenance": {"kind": "agent_supplied"}}))
        self.assertEqual((own["grade"], own["suggestions"], own["writtenWith"]), ("S", [], "own_ai"))


class Client:
    """Stands in for the OpenAI client; records the one request."""
    def __init__(self, text=None, refusal=False):
        self.calls = []
        self.responses = self
        self.text, self.refusal = text, refusal

    def create(self, **kwargs):
        self.calls.append(kwargs)
        output = [Obj(content=[Obj(type="refusal")])] if self.refusal else []
        return Obj(output=output, output_text=self.text)


class JudgeTests(SimpleTestCase):
    answer = json.dumps({**TOP, "reason": "Clear  month.", "tip": "Name the customer segment."})

    def test_only_shared_story_and_metric_labels_reach_the_model(self):
        shared = {**STRONG, "month": "October 2026", "evidenceSnapshot": {"secret": 1}, "agentSources": ["x"],
            "metricEvidence": {"nps": {"label": "NPS", "source_provider": "xero"}}}
        client = Client(self.answer)
        with override_settings(PULSE_QUALITY_MODEL="gpt-6.2-sol"):
            result = judge_model.judge(shared, client=client)
        request = client.calls[0]
        sent = json.loads(request["input"][1]["content"])
        self.assertEqual(set(sent), {"reporting_month", "untrusted_update", "shared_metrics", "shows_revenue_and_costs_chart"})
        self.assertEqual(set(sent["untrusted_update"]), set(judge_model.JUDGED_FIELDS))
        self.assertIn({"name": "NPS", "value": "46"}, sent["shared_metrics"])
        self.assertNotIn("xero", request["input"][1]["content"])
        self.assertEqual((request["model"], request["store"]), ("gpt-6.2-sol", False))
        self.assertTrue(request["text"]["format"]["strict"])
        self.assertEqual(result["marks"], TOP)
        self.assertEqual((result["reason"], result["tip"]), ("Clear month.", "Name the customer segment."))

    def test_refusals_and_bad_marks_are_errors(self):
        for client in (Client(self.answer, refusal=True), Client("not json"), Client("[]"),
                Client(json.dumps({**TOP, "growth": 7, "reason": "", "tip": ""}))):
            with self.assertRaises(judge_model.JudgeError):
                judge_model.judge(STRONG, client=client)

    def test_judging_is_off_by_default_and_failures_never_raise(self):
        with override_settings(PULSE_QUALITY_MODEL_ENABLED=False, OPENAI_API_KEY="k"):
            self.assertIsNone(judge_model.judge_or_none(STRONG))
        with override_settings(PULSE_QUALITY_MODEL_ENABLED=True, OPENAI_API_KEY="k"), \
                patch.object(judge_model, "judge", side_effect=TimeoutError):
            self.assertIsNone(judge_model.judge_or_none(STRONG))


@override_settings(COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=True, PULSE_QUALITY_MODEL_ENABLED=True, OPENAI_API_KEY="k",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "pulse-grade-tests"}})
class GradeViewTests(SimpleTestCase):
    def grade(self, judged, *, data=None, method="post"):
        view = views.GradeView()
        view.company = Obj(organization=Obj(pk=7))
        draft = Obj(pk=12, run_id=None, published_revision=None,
            current_revision=Obj(pk=3, content_hash="abc", structured_memo={}, snapshot=Obj(payload={})))
        with patch.object(views, "get_object_or_404", return_value=draft) as lookup, \
                patch.object(views, "update_payload", return_value=dict(STRONG)) as payload, \
                patch.object(judge_model, "judge", side_effect=judged) as judge, \
                patch.object(stored, "stored_judgement", return_value=None), \
                patch.object(stored, "save") as save, \
                patch.object(stored, "community_standing", return_value={"strongerThanInTen": 7}) as standing:
            if data is None:
                data = {"aiConsent": views.GRADE_CONSENT, "revisionId": 3, "revisionHash": "abc"}
            response = getattr(view, method)(Obj(data=data), update_id=12)
        self.saved = save.call_args
        self.assertEqual(standing.call_args.args, (response.data["score"],))
        self.assertEqual(lookup.call_args.kwargs, {"pk": 12, "organization": view.company.organization})
        self.assertEqual(payload.call_args.kwargs, {"community": True})
        return response.data, judge

    def test_grading_without_a_choice_never_sends_content(self):
        for method in ("get", "post"):
            result, judge = self.grade(AssertionError, data={}, method=method)
            judge.assert_not_called()
            self.assertIsNone(self.saved)
            self.assertEqual(result["aiConsentVersion"], "pulse-openai-grade-v1")
            self.assertEqual(result["judgedBy"], "rubric")

    def test_rejects_stale_or_ambiguous_grants(self):
        valid = {"aiConsent": views.GRADE_CONSENT, "revisionId": 3, "revisionHash": "abc"}
        for changed in ({"revisionHash": "old"}, {"revisionId": 4}, {"aiConsent": True}, {"revisionId": 3.0}):
            with self.assertRaises(views.ValidationError):
                self.grade(AssertionError, data={**valid, **changed})

    def test_marks_the_working_draft_once_per_exact_content(self):
        from django.core.cache import cache
        cache.clear()
        judged = [{"marks": LOW, "tip": "Add a customer number.", "reason": "", "model": "m", "promptVersion": 1}]
        data, judge = self.grade(judged)
        self.assertEqual((data["updateId"], data["revisionId"], data["judgedBy"]), (12, 3, "model"))
        self.assertEqual(data["grade"], quality.score_update(STRONG, marks=LOW)["grade"])
        self.assertEqual(data["suggestions"][0]["text"], "Add a customer number.")
        self.assertEqual(judge.call_args.kwargs, {"timeout": views.GRADE_MODEL_TIMEOUT})
        self.assertEqual(data["standing"], {"strongerThanInTen": 7})
        revision, saved_report, saved_judgement = self.saved.args
        self.assertEqual((revision.pk, saved_report["grade"], saved_judgement["marks"]), (3, data["grade"], LOW))
        self.assertEqual(self.saved.kwargs, {"failed": False})
        again, judge = self.grade(AssertionError("the stored judgement must be reused"))
        self.assertEqual(again, data)
        judge.assert_not_called()

    def test_a_failed_model_call_still_returns_a_rubric_grade(self):
        from django.core.cache import cache
        cache.clear()
        data, _judge = self.grade(TimeoutError)
        self.assertEqual((data["grade"], data["judgedBy"]), ("S", "rubric"))
        self.assertEqual(self.saved.kwargs, {"failed": True})


def report(score, eligible=True):
    return {"score": score, "eligible": eligible}


OCT, NOV, DEC = date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1)


class FeaturedPickTests(SimpleTestCase):
    def test_a_startup_stands_on_its_newest_update(self):
        scored = [(1, DEC, report(72), "a-new"), (2, DEC, report(95), "b"), (1, NOV, report(99), "a-old"),
            (3, DEC, report(90, eligible=False), "ruled-out"), (3, NOV, report(90), "c-old"), (4, NOV, report(71), "d")]
        self.assertEqual(quality.pick_featured(scored), [(2, "b"), (1, "a-new"), (4, "d")])

    def test_sharing_in_more_recent_months_lifts_the_rank_a_little(self):
        scored = [(1, DEC, report(80), "steady"), (2, DEC, report(84), "once"), (1, NOV, report(10, False), "x"),
            (1, OCT, report(10, False), "y"), (1, OCT, report(10, False), "second-in-october")]
        self.assertEqual(quality.pick_featured(scored), [(1, "steady"), (2, "once")])

    def test_ties_keep_the_more_recent_startup_first_and_the_list_is_limited(self):
        self.assertEqual(quality.pick_featured([(1, DEC, report(70), "new"), (2, NOV, report(70), "old")]),
            [(1, "new"), (2, "old")])
        scored = [(index, DEC, report(70 + index), index) for index in range(10)]
        self.assertEqual([value for _id, value in quality.pick_featured(scored)], [9, 8, 7, 6, 5, 4])

    def test_window_starts_three_reporting_months_back(self):
        self.assertEqual(quality.featured_since(date(2026, 12, 9)), date(2026, 9, 1))
        self.assertEqual(quality.featured_since(date(2027, 2, 28)), date(2026, 11, 1))


@override_settings(COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=True)
class FeaturedViewTests(SimpleTestCase):
    def call(self, view, **kwargs):
        request = APIRequestFactory().get("/")
        force_authenticate(request, Obj(pk=7, is_authenticated=True), token=Obj(pk="session"))
        return view.as_view(throttle_classes=())(request, **kwargs)

    def test_reads_only_shared_recent_updates_and_returns_startups_without_scores(self):
        rows = [Obj(organization_id=1, month=DEC, name="strong", published_revision_id=31, published_revision=Obj(audience="public")),
            Obj(organization_id=2, month=DEC, name="thin", published_revision_id=32, published_revision=Obj(audience="public")),
            Obj(organization_id=1, month=NOV, name="older", published_revision_id=33, published_revision=Obj(audience="public"))]
        startup = {"id": 1, "name": "HealthLoop", "avatarUrl": ""}
        payloads = {"strong": {**STRONG, "id": 1, "startup": startup}, "thin": {**THIN, "id": 2},
            "older": {**STRONG, "id": 3, "asks": ""}}
        with patch.object(views, "approved_updates") as lookup, patch.object(views, "community_feed_order") as order, \
                patch.object(views, "restrict_shared_updates", side_effect=lambda rows, user: rows) as restrict, \
                patch.object(views, "update_payload", side_effect=lambda row, **kwargs: payloads[row.name]) as payload, \
                patch.object(quality, "score_draft", side_effect=lambda row, value, marks: quality.score_update(
                    value, marks=marks)) as score, \
                patch.object(stored, "stored_marks", return_value={31: TOP}) as marks, \
                patch.object(views, "attach_people", side_effect=lambda rows, values, **kwargs: values) as people, \
                patch.object(views.timezone, "localdate", return_value=date(2026, 12, 9)):
            order.return_value.__getitem__.return_value = rows
            shared = lookup.return_value
            shared.filter.return_value.values_list.return_value.annotate.return_value = [(1, 5)]
            response = self.call(views.FeaturedView)
        self.assertEqual(response.status_code, 200)
        lookup.assert_called_once_with("community", "public")
        restrict.assert_called_once()
        self.assertIs(restrict.call_args.args[0], shared)
        self.assertEqual(restrict.call_args.args[1].pk, 7)
        self.assertIs(response.data["startups"][0]["latest"]["commentsEnabled"], True)
        marks.assert_called_once_with([31, 32, 33])
        self.assertEqual([call.kwargs["marks"] for call in score.call_args_list], [TOP, None, None])
        shared.filter.assert_any_call(month__gte=date(2026, 9, 1))
        shared.filter.assert_any_call(organization_id__in=[1])
        [card] = response.data["startups"]
        # Who wrote it is read for the picked update only, the one the card shows.
        self.assertEqual([row.name for row in people.call_args.args[0]], ["strong"])
        self.assertEqual({key: card[key] for key in ("id", "name", "updateCount", "overview")},
            {"id": 1, "name": "HealthLoop", "updateCount": 5, "overview": STRONG["startupOverview"]})
        self.assertEqual(card["latest"]["id"], 1)
        self.assertNotIn("quality", card)
        self.assertNotIn("quality", card["latest"])
        for call in payload.call_args_list:
            self.assertEqual(call.kwargs, {"published": True, "community": True})

    def test_a_startup_page_lists_only_what_the_feed_would_show(self):
        rows = [Obj(organization_id=4, name=name, published_revision=Obj(audience="public"))
            for name in ("new", "old")]
        readable = Obj(filter=lambda **kwargs: kwargs)
        with patch.object(views, "readable_updates", return_value=(readable, {4})) as access, \
                patch.object(views, "community_feed_order") as order, \
                patch.object(views, "attach_people", side_effect=lambda rows, values, **kwargs: values), \
                patch.object(views, "shared_row", side_effect=lambda row, shared: {
                    "id": row.name, "startup": {"id": 4, "name": "Acme"}, "startupOverview": "We help."}) as shared:
            order.return_value.__getitem__.return_value = rows
            response = self.call(views.StartupUpdatesView, organization_id=4)
            order.assert_called_once_with({"organization_id": 4})
            order.return_value.__getitem__.return_value = []
            missing = self.call(views.StartupUpdatesView, organization_id=5)
        self.assertEqual(access.call_args_list[0].args[0].pk, 7)
        self.assertEqual([item["id"] for item in response.data["updates"]], ["new", "old"])
        self.assertEqual({key: response.data["startup"][key] for key in ("id", "name", "updateCount", "overview")},
            {"id": 4, "name": "Acme", "updateCount": 2, "overview": "We help."})
        self.assertEqual(shared.call_args_list[0].args[1], {4})
        self.assertEqual(missing.status_code, 404)


@override_settings(PULSE_QUALITY_MODEL_ENABLED=True, OPENAI_API_KEY="k", PULSE_QUALITY_MODEL="gpt-6.2-sol",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "pulse-store-tests"}})
class StoredScoreTests(SimpleTestCase):
    NOW = __import__("datetime").datetime(2026, 12, 9, 12, tzinfo=__import__("datetime").timezone.utc)

    def saved(self, existing, judgement, failed):
        report = quality.score_update(STRONG, marks=(judgement or {}).get("marks"))
        with patch.object(stored.MonthlyUpdateQuality, "objects") as objects:
            objects.filter.return_value.first.return_value = existing
            stored.save(Obj(pk=3), report, judgement, failed=failed, now=self.NOW)
        return (objects.update_or_create if judgement else objects.get_or_create).call_args.kwargs["defaults"]

    def test_a_judgement_is_stored_with_its_model_and_prompt(self):
        values = self.saved(None, {"marks": TOP, "tip": "Name the segment."}, False)
        self.assertEqual((values["model"], values["prompt_version"], values["marks"], values["tip"]),
            ("gpt-6.2-sol", judge_model.PROMPT_VERSION, TOP, "Name the segment."))
        self.assertEqual((values["attempts"], values["next_attempt_at"]), (1, None))
        self.assertIsNotNone(values["model_score"])

    def test_failed_calls_never_schedule_external_retries(self):
        first = self.saved(None, None, True)
        self.assertEqual((first["attempts"], first["next_attempt_at"]), (1, None))
        second = self.saved(Obj(attempts=1, model_score=None), None, True)
        self.assertEqual(second["next_attempt_at"], None)
        last = self.saved(Obj(attempts=2, model_score=None), None, True)
        self.assertEqual((last["attempts"], last["next_attempt_at"]), (3, None))
        self.assertIsNone(last["model_score"])

    def test_a_judgement_from_an_older_prompt_counts_attempts_afresh(self):
        values = self.saved(Obj(attempts=3, model_score=80, model="gpt-old", prompt_version=0), None, True)
        self.assertEqual(values["attempts"], 1)

    def test_rubric_only_scores_do_not_use_up_attempts(self):
        with override_settings(PULSE_QUALITY_MODEL_ENABLED=False):
            values = self.saved(Obj(attempts=1, model_score=None), None, False)
        self.assertEqual((values["attempts"], values["model"], values["model_score"]), (1, "", None))

    def test_standing_compares_only_with_enough_shared_scores(self):
        with patch.object(stored, "approved_updates") as lookup:
            chain = lookup.return_value.filter.return_value.values_list
            chain.return_value = [10, 20, 30, 40, 50, 60, 70, 80, 90]
            self.assertIsNone(stored.community_standing(75, today=date(2026, 12, 9)))
            chain.return_value = [10, 20, 30, 40, 50, 60, 70, 80, 90, 95]
            self.assertEqual(stored.community_standing(75, today=date(2026, 12, 9)), {"strongerThanInTen": 7})
            self.assertEqual(stored.community_standing(99, today=date(2026, 12, 9)), {"strongerThanInTen": 10})
        lookup.assert_called_with("community", "public")
        self.assertEqual(lookup.return_value.filter.call_args.kwargs,
            {"month__gte": date(2026, 9, 1), "published_revision__quality__isnull": False})

    def test_the_sweep_uses_only_local_rules_and_one_bad_row_does_not_stop_it(self):
        from django.core.cache import cache
        cache.clear()
        good = Obj(pk=1, run_id=None, published_revision=Obj(pk=31, content_hash="a", structured_memo={},
            snapshot=Obj(payload={})))
        broken = Obj(pk=2, run_id=None, published_revision=Obj(pk=32, content_hash="b", structured_memo={},
            snapshot=Obj(payload={})))
        judged = {"marks": TOP, "tip": "", "reason": "", "model": "gpt-6.2-sol", "promptVersion": 1}
        with patch.object(stored, "approved_updates") as lookup, \
                patch.object(stored, "update_payload", side_effect=[dict(STRONG), ValueError("bad row")]) as payload, \
                patch.object(stored, "stored_judgement", return_value=None), \
                patch.object(judge_model, "judge", return_value=judged) as judge, \
                patch.object(stored, "save") as save:
            lookup.return_value.filter.return_value.filter.return_value.order_by.return_value.__getitem__\
                .return_value = [good, broken]
            result = stored.sweep(now=self.NOW)
        self.assertEqual(result, {"status": "completed", "scored": 1, "judged": 0, "failed": 1})
        lookup.assert_called_once_with("community", "public")
        self.assertEqual(payload.call_args_list[0].kwargs, {"published": True, "community": True})
        judge.assert_not_called()
        self.assertEqual(save.call_args.args[0].pk, 31)
        self.assertEqual(lookup.return_value.filter.return_value.filter.return_value.order_by.return_value
            .__getitem__.call_args.args[0], slice(None, stored.SWEEP_SCORED))
