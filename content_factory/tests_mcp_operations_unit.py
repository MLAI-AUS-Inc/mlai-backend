"""Database-free article MCP service admission and replay tests. What an agent does with a draft: ``founder_articles``."""
import hashlib
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from content_factory import mcp_operations as operations


@override_settings(COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test")
class ArticleMCPServiceTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=7)
        self.company = SimpleNamespace(pk=uuid4(), name="Synthetic startup", profile=SimpleNamespace(user_id=7, role="founder", ROLE_FOUNDER="founder"),
                                       organization=SimpleNamespace(pk=1, id=1, domain="example.test"))
        self.context = operations.context_for(self.user, self.company)
        self.manager = MagicMock()
        self.manager.filter.return_value.order_by.return_value.first.return_value = None
        self.model = SimpleNamespace(objects=self.manager)
        self.args = {"companyId": str(self.company.pk), "topic": "Synthetic topic", "expectedCostPoints": 6,
                     "idempotencyKey": str(uuid4())}
        self.run = SimpleNamespace(pk=1, run_id="article-1", workflow="article_generation", status="completed",
                                   run_request={"saved_article": True}, organization_id=1, result={})
        self.dispatch_manager = MagicMock()
        self.dispatch_manager.filter.return_value.first.return_value = None
        dispatch_patch = patch.object(operations, "ContentFactoryDispatchOutbox", SimpleNamespace(objects=self.dispatch_manager))
        dispatch_patch.start()
        self.addCleanup(dispatch_patch.stop)

    def test_without_a_draft_an_agent_hears_why(self):
        cases = (("cancelled", True, {}, "stopped before its draft was saved"), ("failed", True, {}, "stopped before its draft was saved"),
                 ("running", True, {}, "still being written"), ("completed", True, {"draft_deleted_at": "2026-12-25"}, "was deleted"),
                 ("completed", False, {}, "no draft of this article in MLAI Chat"))
        for status, marked, result, words in cases:
            run = SimpleNamespace(**{**vars(self.run), "status": status, "run_request": {"saved_article": marked}, "result": result})
            with self.subTest(status=status, marked=marked, result=result), patch.object(operations, "owned_run", return_value=run), \
                    patch("founder_articles.runs.shown", return_value=(run, None)) as asked:
                for call in (operations.draft, operations.publication):
                    with self.assertRaises(operations.ArticleOperationError) as caught:
                        call(self.user, self.company, "article-1")
                    self.assertEqual(caught.exception.status_code, 409)
                    self.assertIn(words, str(caught.exception.detail["detail"]))
                    self.assertEqual(caught.exception.detail.get("runStatus"), status if marked else None)
                self.assertIs(asked.called, marked)

    def test_nonfounder_and_changed_owner_never_reach_remote(self):
        for field, value in (("user_id", 8), ("role", "investor")):
            with self.subTest(field=field):
                old = getattr(self.company.profile, field)
                setattr(self.company.profile, field, value)
                with patch.object(operations.views, "_get_config") as config, self.assertRaises(PermissionDenied):
                    operations.capabilities(self.user, self.company)
                config.assert_not_called()
                setattr(self.company.profile, field, old)

    def test_foreign_or_nonarticle_run_never_reaches_worker(self):
        self.manager.prefetch_related.return_value.filter.return_value.first.return_value = self.run
        for change in ({"organization_id": 2}, {"workflow": "startup_autofill"}):
            previous = {key: getattr(self.run, key) for key in change}
            for key, value in change.items():
                setattr(self.run, key, value)
            with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations.views, "_call_content_factory_run_status") as remote, self.assertRaises(PermissionDenied):
                operations.run_status(self.user, self.company, "article-1")
            remote.assert_not_called()
            for key, value in previous.items():
                setattr(self.run, key, value)

    def test_generation_uses_the_shared_service_and_asks_nothing_about_the_website(self):
        for stock in (False, True):  # Claude's rules allow only stock pictures.
            with self.subTest(stock=stock), patch.object(operations.views, "ContentFactoryRun", self.model), \
                    patch.object(operations, "_request_lock", return_value=nullcontext()), \
                    patch.object(operations.views, "start_article_generation", return_value=Response({"runId": "new-1", "status": "queued"}, status=202)) as start:
                result = operations.start(self.user, self.company, self.args, stock_images_only=stock)
            self.assertFalse(result["replayed"])
            payload = start.call_args.kwargs["data"]
            self.assertEqual(set(payload), {"topic", "expectedCostPoints", "clientRequestId", *(["image_source"] if stock else [])})
            self.assertEqual(payload["expectedCostPoints"], 6)
            self.assertEqual(len(start.call_args.kwargs["request_hash"]), 64)
            self.assertLessEqual(len(payload["clientRequestId"]), 100)
            self.assertEqual((payload.get("image_source"), result.get("imageSource")), ("stock", "stock") if stock else (None, None))

    def test_research_keeps_bounded_quote_and_identity(self):
        value = {"companyId": str(self.company.pk), "topic": "Synthetic", "requestedTopicCount": 3, "expectedCostPoints": 3, "idempotencyKey": str(uuid4())}
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_research", return_value=Response({"runId": "research-1"}, status=202)) as start:
            operations.start(self.user, self.company, value, research=True)
        data = start.call_args.kwargs["data"]
        self.assertEqual((data["requestedTopicCount"], data["expectedCostPoints"], data["customTopicTitle"]), (3, 3, "Synthetic"))

    def test_paid_transport_retry_returns_durable_run_without_charge_or_dispatch(self):
        self.run.run_request["mcp_request_hash"] = hashlib.sha256(json.dumps(self.args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.manager.filter.return_value.order_by.return_value.first.return_value = self.run
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "_run_start_payload", return_value={"runId": "article-1"}), patch.object(operations.views, "start_article_generation") as start:
            result = operations.start(self.user, self.company, self.args)
        self.assertTrue(result["replayed"])
        start.assert_not_called()

    def test_key_reuse_for_different_payload_is_rejected_before_billing(self):
        self.run.run_request["mcp_request_hash"] = "different"
        self.manager.filter.return_value.order_by.return_value.first.return_value = self.run
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_generation") as start, self.assertRaises(operations.ArticleOperationError):
            operations.start(self.user, self.company, self.args)
        start.assert_not_called()

    def test_crash_after_charge_reuses_original_outbox_without_new_run_or_analytics(self):
        request_hash = hashlib.sha256(json.dumps(self.args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        dispatch = SimpleNamespace(run_id="", client_request_id="reserved-1", state="pending",
            payload={"request": {"roo_points_requested_by_user_id": self.user.pk, "mcp_request_hash": request_hash, "analytics_article_id": "original-analytics"}})
        self.dispatch_manager.filter.return_value.first.return_value = dispatch
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_generation") as start:
            result = operations.start(self.user, self.company, self.args)
        self.assertEqual(result["runId"], "reserved-1")
        self.assertTrue(result["dispatchPending"])
        self.assertTrue(result["replayed"])
        start.assert_not_called()

    def test_pending_dispatch_status_is_owner_scoped_and_performs_no_remote_work(self):
        dispatch = SimpleNamespace(run_id="", client_request_id="reserved-1", state="pending",
            payload={"request": {"roo_points_requested_by_user_id": self.user.pk, "mcp_request_hash": "original-hash"}})
        self.dispatch_manager.filter.return_value.first.return_value = dispatch
        with patch.object(operations, "owned_run", side_effect=PermissionDenied("no local run")), \
             patch.object(operations.views, "_call_content_factory_run_status") as remote:
            result = operations.run_status(self.user, self.company, "reserved-1")
        self.assertTrue(result["dispatchPending"])
        remote.assert_not_called()
        dispatch.payload["request"]["roo_points_requested_by_user_id"] = 8
        with patch.object(operations, "owned_run", side_effect=PermissionDenied("no local run")), self.assertRaises(PermissionDenied):
            operations.run_status(self.user, self.company, "reserved-1")

    def test_research_crash_retry_reuses_original_durable_inputs_and_rejects_changed_topic(self):
        arguments = {"companyId": str(self.company.pk), "topic": "Original research", "requestedTopicCount": 3,
                     "expectedCostPoints": 3, "idempotencyKey": str(uuid4())}
        request_hash = hashlib.sha256(json.dumps(arguments, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        dispatch = SimpleNamespace(run_id="", client_request_id="research-reserved", state="pending",
            payload={"request": {"roo_points_requested_by_user_id": self.user.pk, "mcp_request_hash": request_hash}})
        self.dispatch_manager.filter.return_value.first.return_value = dispatch
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_research") as start:
            result = operations.start(self.user, self.company, arguments, research=True)
            self.assertTrue(result["replayed"])
            self.assertEqual(result["runId"], "research-reserved")
            expected_key = "vibe-research:" + hashlib.sha256(
                f"{self.user.pk}:{self.company.pk}:{operations._paid_identity(self.user, self.company, arguments['idempotencyKey'], 'research')}".encode()).hexdigest()
            self.assertEqual(self.dispatch_manager.filter.call_args.kwargs["client_request_id"], expected_key)
            with self.assertRaises(operations.ArticleOperationError):
                operations.start(self.user, self.company, {**arguments, "topic": "Changed topic, same price"}, research=True)
        start.assert_not_called()

    def test_price_or_setup_refusal_keeps_canonical_structured_error(self):
        response = Response({"code": "roo_points_quote_changed", "costPoints": 7}, status=409)
        with self.assertRaises(operations.ArticleOperationError) as error:
            operations.result_payload(response)
        self.assertEqual(str(error.exception.detail["code"]), "roo_points_quote_changed")
        self.assertEqual(str(error.exception.detail["costPoints"]), "7")
        self.assertEqual(error.exception.status_code, 409)
