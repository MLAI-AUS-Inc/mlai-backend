"""Test the boundaries between storage, acceptance and observation, without a database."""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .article_briefs import BriefError
from .reviewed_article import writer_fields
from .service_views import (
    _merge_django_owned_run_request, _merge_django_owned_run_result, _worker_article_admission_response,
)
from .tests_article_briefs_unit import BRIEF, CHOICE, ONCE, Workspace
from .vibe_marketing_views import _merge_django_owned_article_result

PLAN = dict(reader_task="Plant herbs", distinct_contribution="A renter's movable layout",
            acceptance_criteria=["Use pots only.", "No drilling."])


class ReviewedInputsTests(SimpleTestCase):
    def setUp(self):
        self.workspace = Workspace()
        self.service = self.workspace.device()

    def project(self, review):
        return writer_fields(review, strategy=self.workspace.strategy, **PLAN)

    def test_accepted_notes_are_separate_from_unsent_text_and_catalogue(self):
        saved, _ = self.service.create("once", {**BRIEF, "selection": CHOICE})
        with self.assertRaises(BriefError):
            self.project(saved)
        review = self.service.resolve_review(saved["id"], 1)
        order = self.project(review)
        self.assertEqual(order["editorial_brief"]["offer_id"], "studio")
        self.assertEqual(order["editorial_brief"]["audience_id"], "BUILDER")
        self.assertEqual(order["target_keyword"], "shade loving herbs")
        self.assertEqual(order["topic"], BRIEF["reviewTitle"])
        self.assertNotIn(BRIEF["privateNotes"], str(order))
        self.assertNotIn("article_only_reader", order["reviewed_instructions"])
        self.assertEqual(order["reviewed_instructions"]["notes"], BRIEF["writerNotes"])
        old = deepcopy(order)
        review["voice"]["label"] = "later edit"
        review["outline"].clear()
        self.assertEqual(order, old)
        self.workspace.strategy.clear()
        with self.assertRaises(BriefError):
            self.project(review)

    @override_settings(MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=True)
    def test_single_article_reader_cannot_carry_an_offer_or_mutate_catalogue(self):
        before = deepcopy(self.workspace.strategy)
        saved, _ = self.service.create("one-off", {**BRIEF, "ending": None, "reader": ONCE})
        review = self.service.resolve_review(saved["id"], 1)
        result = self.project(review)
        self.assertIsNone(result["editorial_brief"])
        self.assertEqual(result["reviewed_instructions"]["article_only_reader"]["description"], ONCE["description"])
        self.assertEqual(self.workspace.strategy, before)
        self.assertNotIn("source_run_id", result)
        self.assertEqual(result["topic"], result["target_keyword"])
        with self.assertRaises(BriefError):
            self.project({**review, "ending": BRIEF["ending"]})
        with override_settings(MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=False), self.assertRaises(BriefError):
            self.project(review)

    def test_worker_reports_cannot_issue_or_rewrite_delivery_or_instructions(self):
        receipt = {"research_delivery_v1": {"delivery": {"qualifying": 1}}}
        for merge in (_merge_django_owned_run_result, _merge_django_owned_article_result):
            self.assertEqual(merge({}, receipt), {})
            self.assertEqual(merge(receipt, {"research_delivery_v1": {}}), receipt)
            self.assertEqual(merge(receipt, {}), receipt)
        accepted = {"reviewed_instructions": {"version": 1}, "reviewed_research": {"country": "AU"},
                    "settlement_policy": "manual_topic_v1"}
        self.assertEqual(_merge_django_owned_run_request({}, accepted), {})
        self.assertEqual(_merge_django_owned_run_request(accepted, {k: None for k in accepted}), accepted)

    def test_worker_requires_opt_in_and_current_rights_without_changing_legacy_answers(self):
        user = SimpleNamespace(pk=1)
        org = SimpleNamespace(domain="synthetic.example")
        params = {"domain": org.domain, "requested_by_slack_user_id": "actor",
                  "delivery_mode": "content_only", "delivery_mode_confirmed": "true"}
        self.enterContext(patch("core.actor_ids.actor_ids_for_user", return_value=["actor"]))
        self.enterContext(patch("integrations.services.github_installations.resolve_user_for_actor_id", return_value=user))
        self.enterContext(patch("content_factory.activation.writer_context", return_value=SimpleNamespace(organization=org)))
        check = self.enterContext(patch("content_factory.reviewed_article.locked_briefs"))

        def read():
            return _worker_article_admission_response(SimpleNamespace(query_params=params))

        self.assertNotIn("canUseArticleOnlyReader", read().data["articleCapabilities"])
        params["article_only_reader"] = "1"
        with override_settings(MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=False):
            self.assertEqual(read().status_code, 403)
            check.assert_not_called()
        with override_settings(MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=True):
            check.return_value = nullcontext(SimpleNamespace(can_use_one_off=True))
            self.assertTrue(read().data["articleCapabilities"]["canUseArticleOnlyReader"])
            check.side_effect = BriefError(403, "removed", "Not available.")
            self.assertEqual(read().status_code, 403)
            self.assertEqual(check.call_count, 2)
            with override_settings(CONTENT_FACTORY_READ_ONLY=True):
                self.assertEqual(read().status_code, 403)
                self.assertEqual(check.call_count, 2)

    def test_sparse_callbacks_and_early_remote_rows_keep_the_accepted_scope(self):
        from unittest.mock import Mock
        from .dispatch_binding import _merge_provisional_into_real
        from .editorial_run_state import EditorialRunConflict, merge_editorial_run_snapshot

        article = {"reviewed_instructions": {"version": 1, "article_only_reader": ONCE},
                   "author_id": "founder", "target_keyword": "shade loving herbs", "topic": "Three pots"}
        research = {"reviewed_research": {"version": 1, "country": "AU"}, "settlement_policy": "manual_topic_v1",
                    "preferred_audience_id": "reader", "requested_topic_count": 3, "custom_topic_keyword": "pots"}
        for workflow, fields in (("direct_generate", article), ("auto_discovery", research)):
            saved = {**fields, "client_request_id": "token"}
            injected = {**dict.fromkeys(fields, "forged"), "content_island_slug" if fields is research else "source_run_id": "other"}
            self.assertEqual(_merge_django_owned_run_request(saved, injected), saved)
            self.assertEqual(_merge_django_owned_run_request(saved, {}), saved)
            common = dict(workflow=workflow, domain="garden.example", github_repo="", slack_user_id="actor")
            token = SimpleNamespace(run_request=saved, **common)
            target = SimpleNamespace(run_request={"remote": "already received"}, save=Mock(), **common)
            _merge_provisional_into_real(token, target)
            self.assertEqual(target.run_request, {**saved, "remote": "already received"})
            target.run_request["client_request_id"] = "different"
            with self.assertRaises(EditorialRunConflict):
                _merge_provisional_into_real(token, target)
        with self.assertRaises(EditorialRunConflict):
            merge_editorial_run_snapshot({"run_request": article}, {"run_request": {"editorialBrief": {"changed": True}}})
