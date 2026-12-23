"""Database-free article MCP service admission, replay and founder-review tests."""
import hashlib
import json
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from content_factory import mcp_operations as operations
from content_factory.article_publish_approval import make_article_publish_approval_receipt, RECEIPT_KEY
from content_factory.models import WrittenArticle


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
                     "idempotencyKey": str(uuid4()), "websiteConnection": {"website_connection_id": str(uuid4()), "connection_generation": 2, "connection_target_id": "articles"}}
        self.run = SimpleNamespace(pk=1, run_id="article-1", workflow="article_generation", status="awaiting_approval",
            approval_state="approval_required", run_request={}, organization_id=1, github_repo="fixture/site", result={
                "generation": 0, "livePreview": {"previewUrl": "https://preview.example.test/article-1", "exactRender": True,
                    "resumeGeneration": 0, "proof": {"commitSha": "a" * 40}},
                "article_preview_quality": {"status": "passed", "preview_url": "https://preview.example.test/article-1",
                    "resume_generation": 0, "inputs_sha256": "b" * 64}})
        self.config = SimpleNamespace(github_repo="fixture/site", default_publish_target_id="articles")
        self.dispatch_manager = MagicMock()
        self.dispatch_manager.filter.return_value.first.return_value = None
        dispatch_patch = patch.object(operations, "ContentFactoryDispatchOutbox", SimpleNamespace(objects=self.dispatch_manager))
        dispatch_patch.start()
        self.addCleanup(dispatch_patch.stop)
        # This startup writes on the older path, so nothing is kept in founder_articles. That app tests the newer one.
        for name, value in (("website.writes_on_new_path", False), ("agents.listed", [])):
            older_path = patch(f"founder_articles.{name}", return_value=value)
            older_path.start()
            self.addCleanup(older_path.stop)

    def test_stopped_run_draft_says_it_stopped_not_still_preparing(self):
        """A cancelled run's 409 names the stop; a live run's 409 passes through unchanged."""
        pending = Response({"detail": "The article is still being prepared."}, status=409)
        for status, closed in (("cancelled", True), ("failed", True), ("running", False)):
            with self.subTest(status=status):
                run = SimpleNamespace(**{**vars(self.run), "status": status})
                with patch.object(operations, "owned_run", return_value=run), \
                        patch.object(operations.views, "_latest_review_ready_component_revision", return_value=None), \
                        patch("content_factory.article_review_views.remote_review", return_value=pending), \
                        self.assertRaises(operations.ArticleOperationError) as caught:
                    operations.draft(self.user, self.company, "article-1")
                detail = caught.exception.detail
                self.assertEqual(caught.exception.status_code, 409)
                if closed:
                    self.assertEqual(detail["runStatus"], status)
                    self.assertNotIn("still being prepared", str(detail["detail"]))
                else:
                    self.assertIn("still being prepared", str(detail["detail"]))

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

    @contextmanager
    def _private_reviews(self, *, extra_runs=(), revisions=(), written=(), children=(), posted=None):
        self.run.domain = self.company.organization.domain
        self.run.current_step = "await_review"
        self.run.acceptance_summary = {}
        self.run.steps = Mock()
        self.run.steps.all.return_value = []
        self.run.updated_at = self.run.created_at = None
        self.run.resume_available = False
        self.run.run_request["topic"] = "Private article"
        self.manager.prefetch_related.return_value.filter.return_value.first.return_value = self.run
        self.manager.filter.return_value.only.return_value.iterator.return_value = revisions
        self.manager.filter.return_value.values_list.return_value = children
        candidates = [*extra_runs, self.run]
        # A source can be outside the dashboard's capped identity window.
        identities = [row for row in written if isinstance(row, WrittenArticle)]

        def article_rows(*, organization, source_run_id__in=None):
            self.assertEqual(organization, self.company.organization)
            query = MagicMock()
            if source_run_id__in is None:
                query.only.return_value.__getitem__.side_effect = identities.__getitem__
                query.only.return_value.iterator.return_value = identities
            else:
                query.only.return_value = [row for row in written if row.source_run_id in source_run_id__in]
            return query

        with (patch.object(operations.views, "ContentFactoryRun", self.model),
              patch.object(operations.views, "WrittenArticle") as articles,
              patch.object(operations.views, "OrganizationContentConfig") as configs,
              patch.object(operations.views, "_article_draft_run_window", return_value=(candidates, candidates)),
              patch("content_factory.article_review_views.remote_review") as remote,
              patch("content_factory.article_review_views.apply_article_review_update") as update):
            articles.objects.filter.side_effect = article_rows
            configs.objects.filter.return_value.only.return_value.first.return_value = SimpleNamespace(
                pillar_strategy={"founder_posted_articles": {self.run.run_id: posted} if posted else {}})
            remote.return_value = {"articleId": self.run.run_id, "revision": "r1", "previewPending": False,
                "articleExport": {"version": 1, "status": "ready", "runId": self.run.run_id, "revision": "r1",
                                  "format": "markdown", "markdown": "# Original"},
                "fields": [{"kind": "text", "id": "title", "value": "Original", "capabilities": ["editText"]},
                           {"kind": "text", "id": "protected", "value": "Original", "protected": True},
                           {"kind": "text", "id": "comments", "value": "Original", "capabilities": ["comment"]},
                           {"kind": "image", "id": "hero", "value": "Original"}]}
            update.return_value = Response({"revision": "r2", "previewPending": True, "workerSecret": "redact",
                                            "companyId": "foreign", "runId": "foreign"})
            arguments = {"runId": self.run.run_id, "idempotencyKey": str(uuid4()), "expectedRevision": "r1",
                         "textEdits": [{"fieldId": "title", "originalValue": "Original", "value": "Changed"}]}
            yield remote, update, arguments

    def _assert_private_unavailable(self, arguments):
        with self.assertRaises((operations.ArticleOperationError, PermissionDenied)):
            operations.draft(self.user, self.company, arguments["runId"], private_only=True)
        with self.assertRaises((operations.ArticleOperationError, PermissionDenied)):
            operations.revise(self.user, self.company, arguments, private_only=True)

    def test_private_list_read_and_edit_share_closed_approved_and_public_exclusions(self):
        original = deepcopy(self.run)
        cases = [
            *({"status": value} for value in ("running", "queued", "failed", "blocked", "denied", "cancelled")),
            {"approval_state": "approved"}, {"approval_state": "denied"},
            {"result": {"article_review_approval": {"status": "approved"}}},
            {"run_request": {RECEIPT_KEY: {"action": "approve"}}},
            {"result": {"publish_handoff_pending": True}}, {"result": {"pr_url": "https://example.test/pull/1"}},
            {"status": "completed", "result": {"draft_deleted_at": "2026-01-01"}},
            {"organization_id": 2}, {"workflow": "article_system_setup"},
        ]
        for change in cases:
            self.run = deepcopy(original)
            vars(self.run).update(change)
            with self.subTest(change=change), self._private_reviews() as (remote, update, args):
                self.assertEqual(operations.private_article_drafts(self.user, self.company, limit=10)["drafts"], [])
                self._assert_private_unavailable(args)
                remote.assert_not_called()
                update.assert_not_called()

    def test_private_drafts_reject_written_sources_and_superseded_ancestors_beyond_card_window(self):
        middle = SimpleNamespace(**{**vars(self.run), "run_id": "middle", "workflow": "article_revision",
            "status": "failed", "run_request": {"source_run_id": self.run.run_id}})
        child = SimpleNamespace(**{**vars(middle), "run_id": "latest", "status": "completed",
            "result": {"status": "revision_ready"}, "run_request": {"source_run_id": middle.run_id}})
        for exclusion in ({"written": [SimpleNamespace(source_run_id=self.run.run_id)]}, {"revisions": [child, middle]}):
            with self.subTest(exclusion=exclusion), self._private_reviews(**exclusion) as (remote, update, args):
                self.assertEqual(operations.private_article_drafts(self.user, self.company, limit=1)["drafts"], [])
                self._assert_private_unavailable(args)
                remote.assert_not_called()
                update.assert_not_called()

    def _packaged_article(self):
        """Content packaging records a writing date even before any publication."""
        self.company.organization.domain = "startup-example.invalid"
        self.run.status = "completed"
        self.run.approval_state = "not_required"
        self.run.run_request = {"delivery_mode": "content_only", "delivery_mode_confirmed": True}
        self.run.github_repo = ""
        self.run.result = {"content_package": {"content_packaged": True, "title": "Private article"}}
        return WrittenArticle(organization_id=self.company.organization.pk, source_run_id=self.run.run_id,
            title="Private article", slug="private-article", primary_keyword="private article",
            publish_status="written", published_at=timezone.now())

    def test_direct_draft_link_only_applies_to_private_completed_portable_reviews(self):
        self._packaged_article()
        legacy = operations.review_url(self.company, self.run.run_id)
        self.assertEqual(operations._draft_review_url(self.company, self.run, private_only=False), legacy)
        self.run.status = "awaiting_approval"
        self.assertEqual(operations._draft_review_url(self.company, self.run, private_only=True), legacy)
        self.run.status = "completed"
        self.run.run_request = {"delivery_mode": "review_draft"}
        self.run.result = {}
        self.assertEqual(operations._draft_review_url(self.company, self.run, private_only=True), legacy)

    def test_completed_portable_writing_record_is_still_a_private_editable_draft(self):
        article = self._packaged_article()
        with self._private_reviews(written=[article]) as (remote, update, args):
            listed = operations.private_article_drafts(self.user, self.company, limit=10)
            self.assertEqual(listed["drafts"], [{"runId": self.run.run_id, "title": "Private article",
                "status": "completed", "updatedAt": None}])
            remote.assert_not_called()
            current = operations.draft(self.user, self.company, self.run.run_id, private_only=True)
            self.assertEqual(current["revision"], args["expectedRevision"])
            expected_url = f"https://chat.example.test/my-startup/runs/article-1/draft?company_id={self.company.pk}"
            self.assertEqual(current["reviewUrl"], expected_url)
            saved = operations.revise(self.user, self.company, args, private_only=True)
            self.assertEqual(saved["revision"], "r2")
            self.assertEqual(saved["reviewUrl"], expected_url)
            update.assert_called_once()
            self.assertEqual(update.call_args.kwargs["data"]["textEdits"], args["textEdits"])

    @override_settings(ARTICLES_COPY_WITHOUT_PREVIEW_ENABLED=True)
    def test_saved_portable_markdown_remains_readable_while_preview_rebuilds(self):
        article = self._packaged_article()
        with self._private_reviews(written=[article]) as (remote, update, args):
            remote.return_value["previewPending"] = True
            remote.return_value["fields"][0]["protected"] = True
            current = operations.draft(self.user, self.company, self.run.run_id, private_only=True)
            self.assertTrue(current["previewPending"])
            self.assertEqual(current["reviewUrl"],
                             f"https://chat.example.test/my-startup/runs/article-1/draft?company_id={self.company.pk}")
            self.assertEqual(current["articleExport"]["markdown"], "# Original")
            self.assertEqual(current["fields"], [])
            with self.assertRaises(operations.ArticleOperationError):
                operations.revise(self.user, self.company, args, private_only=True)
            update.assert_not_called()
            with self.settings(ARTICLES_COPY_WITHOUT_PREVIEW_ENABLED=False):
                self._assert_private_unavailable(args)
            for change in ({"revision": "r0"}, {"runId": "foreign"}, {"status": "unavailable"}):
                with self.subTest(change=change), patch.dict(remote.return_value["articleExport"], change):
                    self._assert_private_unavailable(args)
            remote.return_value["pendingUpdate"] = True
            self._assert_private_unavailable(args)

    @override_settings(ARTICLES_COPY_WITHOUT_PREVIEW_ENABLED=True)
    def test_pending_visual_preview_only_permits_verified_private_text_edits(self):
        article = self._packaged_article()
        with self._private_reviews(written=[article]) as (remote, update, args):
            snapshot = remote.return_value
            snapshot.update(previewPending=True, pendingUpdate=False, approved=False)
            for change in ({"pendingUpdate": True}, {"pendingUpdate": None}, {"approved": None},
                           {"pendingResourceRefresh": True}, {"refreshError": "failed"}, {"latestRunId": "new"},
                           {"revisionRunId": "child"}, {"articleId": None}, {"revision": "r0"}):
                with self.subTest(change=change), patch.dict(snapshot, change), self.assertRaises(operations.ArticleOperationError):
                    operations.revise(self.user, self.company, args, private_only=True)
            for change in ({"protected": True}, {"value": "Other"}):
                with patch.dict(snapshot["fields"][0], change), self.assertRaises(operations.ArticleOperationError):
                    operations.revise(self.user, self.company, args, private_only=True)
            update.assert_not_called()
            saved = operations.revise(self.user, self.company, args, private_only=True)
            self.assertTrue(update.call_args.kwargs["portable_text_batch"])
            self.assertEqual(update.call_args.kwargs["data"]["textEdits"], args["textEdits"])
            self.assertEqual(saved["revision"], "r2")

    def test_portable_writing_record_refuses_approval_publication_and_ambiguous_sources(self):
        cases = {
            "approved": {"run": {"approval_state": "approved"}},
            "website draft": {"run": {"run_request": {"delivery_mode": "review_draft"}}},
            "on main": {"article": {"on_main_verified_at": timezone.now()}},
            "pull request": {"article": {"pr_url": "https://example.test/pull/1"}},
            "closed pull request": {"article": {"publish_status": "pr_closed"}},
            "live": {"article": {"publish_status": "live"}},
            "live evidence": {"article": {"live_verified_at": timezone.now()}},
            "wrong source": {"article": {"source_run_id": "different-run"}},
            "identity collision": {"collision": True},
            "local child": {"children": [operations.views._deterministic_publish_child_run_id(self.run.run_id)]},
            "posted by founder": {"posted": {"url": "https://example.test/posted", "check": "pending"}},
        }
        for label, case in cases.items():
            with self.subTest(reason=label):
                article = self._packaged_article()
                vars(self.run).update(case.get("run", {}))
                vars(article).update(case.get("article", {}))
                rows = [article]
                if case.get("collision"):
                    rows.append(WrittenArticle(organization_id=self.company.organization.pk, source_run_id="other-run",
                        title="Another article", slug="another-article", primary_keyword=article.primary_keyword))
                with self._private_reviews(written=rows, children=case.get("children", ()),
                                           posted=case.get("posted")) as (remote, update, args):
                    self.assertEqual(operations.private_article_drafts(self.user, self.company, limit=10)["drafts"], [])
                    self._assert_private_unavailable(args)
                    remote.assert_not_called()
                    update.assert_not_called()

    def test_private_draft_exposes_and_edits_only_ready_owned_fields_and_preserves_replay(self):
        foreign = SimpleNamespace(**{**vars(self.run), "organization_id": 2, "run_id": "foreign",
            "run_request": {"topic": "Private article"}})
        with self._private_reviews(extra_runs=[foreign]) as (remote, update, args):
            listed = operations.private_article_drafts(self.user, self.company, limit=1)
            self.assertEqual(listed["drafts"], [{"runId": self.run.run_id, "title": "Private article",
                "status": "awaiting_approval", "updatedAt": None}])
            remote.assert_not_called()
            read = operations.draft(self.user, self.company, self.run.run_id, private_only=True)
            self.assertEqual([row["id"] for row in read["fields"]], ["title"])
            self.assertEqual(read["reviewUrl"], operations.review_url(self.company, self.run.run_id))
            for edit in ({"fieldId": "hero"}, {"fieldId": "protected"}, {"fieldId": "comments"}, {"originalValue": "Other"}):
                with self.subTest(edit=edit), self.assertRaises(operations.ArticleOperationError):
                    operations.revise(self.user, self.company, {**args, "textEdits": [{**args["textEdits"][0], **edit}]},
                                      private_only=True)
            with self.assertRaises(operations.ArticleOperationError):
                operations.revise(self.user, self.company, {**args, "expectedRevision": "old"}, private_only=True)
            update.assert_not_called()
            saved = operations.revise(self.user, self.company, args, private_only=True)
            self.assertNotIn("workerSecret", saved)
            self.assertEqual(saved["reviewUrl"], read["reviewUrl"])
            self.assertEqual((saved["companyId"], saved["runId"], saved["revision"]), (str(self.company.pk), self.run.run_id, "r2"))
            self.assertEqual(update.call_args.kwargs["data"]["textEdits"], args["textEdits"])
            self.run.result["article_review_updates"] = {args["idempotencyKey"]: {"status": "accepted"}}
            remote.reset_mock()
            self.assertEqual(operations.revise(self.user, self.company, args, private_only=True), saved)
            remote.assert_not_called()

    def test_private_draft_rejects_mismatched_or_unavailable_worker_snapshot(self):
        for change in ({"articleId": "other"}, {"latestRunId": "superseded"}, {"revision": "wrong"},
                       {"approved": True}, {"readOnly": True}, {"previewPending": True}, {"pendingUpdate": True}):
            with self.subTest(change=change), self._private_reviews() as (remote, update, args):
                remote.return_value.update(change)
                self._assert_private_unavailable(args)
                update.assert_not_called()

    def test_general_profile_keeps_its_review_contract(self):
        with self._private_reviews() as (remote, update, args), \
                patch.object(operations.views, "_latest_review_ready_component_revision", return_value=None):
            result = operations.draft(self.user, self.company, self.run.run_id)
            self.assertEqual(result["fields"], remote.return_value["fields"])
            remote.reset_mock()
            operations.revise(self.user, self.company, args)
            remote.assert_not_called()
            update.assert_called_once()

    def test_generation_uses_shared_service_and_immutable_website_tuple(self):
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "_get_config", return_value=self.config), patch.object(operations, "authority_guard", return_value=nullcontext()) as authority, \
             patch.object(operations, "owner_operation_scope", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_generation", return_value=Response({"runId": "new-1", "status": "queued"}, status=202)) as start:
            result = operations.start(self.user, self.company, self.args)
        self.assertFalse(result["replayed"])
        self.assertEqual(authority.call_args.kwargs["action"], "read")
        payload = start.call_args.kwargs["data"]
        self.assertEqual(payload["expectedCostPoints"], 6)
        self.assertEqual(payload["website_connection_id"], self.args["websiteConnection"]["website_connection_id"])
        self.assertEqual(len(start.call_args.kwargs["request_hash"]), 64)
        self.assertLessEqual(len(payload["clientRequestId"]), 100)
        self.assertNotIn("image_source", payload)
        self.assertNotIn("imageSource", result)

    def test_generation_without_the_reviewed_website_is_refused_before_billing(self):
        self.args.pop("websiteConnection")
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_generation") as start, self.assertRaises(ValidationError):
            operations.start(self.user, self.company, self.args)
        start.assert_not_called()

    def test_claude_started_generation_asks_content_factory_for_stock_images_only(self):
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "_get_config", return_value=self.config), patch.object(operations, "authority_guard", return_value=nullcontext()), \
             patch.object(operations, "owner_operation_scope", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_generation", return_value=Response({"runId": "new-1", "status": "queued"}, status=202)) as start:
            result = operations.start(self.user, self.company, self.args, stock_images_only=True)
        self.assertEqual(start.call_args.kwargs["data"]["image_source"], "stock")
        self.assertEqual(result["imageSource"], "stock")

    def test_research_needs_no_website_and_keeps_bounded_quote_and_identity(self):
        value = {"companyId": str(self.company.pk), "topic": "Synthetic", "requestedTopicCount": 3, "expectedCostPoints": 3, "idempotencyKey": str(uuid4())}
        with patch.object(operations.views, "ContentFactoryRun", self.model), patch.object(operations, "_request_lock", return_value=nullcontext()), \
             patch.object(operations.views, "start_article_research", return_value=Response({"runId": "research-1"}, status=202)) as start, \
             patch.object(operations, "authority_guard") as authority:
            operations.start(self.user, self.company, value, research=True)
        authority.assert_not_called()
        data = start.call_args.kwargs["data"]
        self.assertEqual((data["requestedTopicCount"], data["expectedCostPoints"], data["customTopicTitle"]), (3, 3, "Synthetic"))
        self.assertNotIn("website_connection_id", data)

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

    def _approved(self):
        self.run.approval_state = "approved"
        self.run.run_request[RECEIPT_KEY] = make_article_publish_approval_receipt(self.run, actor_id="founder-7")

    def _publication(self):
        with patch.object(operations, "owned_run", return_value=self.run), patch.object(operations.views, "_get_config", return_value=self.config), \
             patch.object(operations.views, "_latest_review_ready_component_revision", return_value=None), \
             patch.object(operations, "scoped_run_contract", return_value=self.args["websiteConnection"]):
            return operations.publication(self.user, self.company, self.run.run_id)

    def test_prepare_does_not_create_founder_approval_from_preview_quality(self):
        before = deepcopy(self.run.run_request)
        state = self._publication()
        self.assertTrue(state["reviewIdentityComplete"])
        self.assertFalse(state["founderApproved"])
        self.assertEqual(self.run.run_request, before)
        self.assertIn("/my-startup/runs/article-1?company_id=", state["reviewUrl"])
        self.assertIn("articleStep=review", state["reviewUrl"])

    def test_unapproved_or_changed_exact_review_cannot_publish(self):
        for condition in ("unapproved", "changed"):
            if condition == "changed":
                self._approved()
            state = self._publication()
            identity = deepcopy(state["reviewIdentity"])
            if condition == "changed":
                identity["commit_sha"] = "c" * 40
            value = {"runId": "article-1", "reviewIdentity": identity, "destination": state["destination"], "idempotencyKey": str(uuid4())}
            with self.subTest(condition=condition), patch.object(operations, "owned_run", return_value=self.run), \
                 patch.object(operations, "publication", return_value=state), patch.object(operations.views, "control_article_run") as action, \
                 self.assertRaises(operations.ArticleOperationError):
                operations.publish(self.user, self.company, value)
            action.assert_not_called()

    def test_superseded_approved_draft_requires_new_founder_review(self):
        self._approved()
        with patch.object(operations, "owned_run", return_value=self.run), patch.object(operations.views, "_get_config", return_value=self.config), \
             patch.object(operations.views, "_latest_review_ready_component_revision", return_value=SimpleNamespace(run_id="new-1")), \
             patch.object(operations, "scoped_run_contract", return_value=self.args["websiteConnection"]):
            state = operations.publication(self.user, self.company, self.run.run_id)
        self.assertFalse(state["founderApproved"])

    def test_new_publish_target_does_not_inherit_approval_for_another_destination(self):
        self._approved()
        self.config.default_publish_target_id = "different-destination"
        state = self._publication()
        self.assertFalse(state["founderApproved"])
        self.assertEqual(state["approvedPublishTargetId"], "articles")

    def test_changed_destination_or_foreign_approver_never_calls_provider(self):
        self._approved()
        state = self._publication()
        for condition in ("destination", "actor"):
            value = {"runId": "article-1", "reviewIdentity": state["reviewIdentity"], "destination": deepcopy(state["destination"]), "idempotencyKey": str(uuid4())}
            if condition == "destination":
                value["destination"]["githubRepo"] = "foreign/site"
            actor = "foreign-founder" if condition == "actor" else "founder-7"
            with self.subTest(condition=condition), patch.object(operations, "owned_run", return_value=self.run), patch.object(operations, "publication", return_value=state), \
                 patch.object(operations.views, "founder_actor_id_for_user", return_value=actor), patch.object(operations.views, "control_article_run") as action, \
                 self.assertRaises((operations.ArticleOperationError, PermissionDenied)):
                operations.publish(self.user, self.company, value)
            action.assert_not_called()

    def test_approved_publish_only_retries_existing_handoff_never_approves_or_merges(self):
        self._approved()
        state = self._publication()
        value = {"runId": "article-1", "reviewIdentity": state["reviewIdentity"], "destination": state["destination"], "idempotencyKey": str(uuid4())}
        with patch.object(operations, "owned_run", return_value=self.run), patch.object(operations, "publication", return_value=state), \
             patch.object(operations.views, "founder_actor_id_for_user", return_value="founder-7"), \
             patch.object(operations, "authority_guard", return_value=nullcontext()) as guard, \
             patch.object(operations, "owner_operation_scope", return_value=nullcontext()), \
             patch.object(operations, "scoped_run_contract", return_value=self.args["websiteConnection"]), \
             patch.object(operations.views, "control_article_run", return_value=Response({"runId": "publish-1"}, status=202)) as action:
            result = operations.publish(self.user, self.company, value)
        self.assertEqual(result["runId"], "publish-1")
        self.assertEqual(guard.call_args.kwargs["action"], "publish")
        self.assertEqual(action.call_args.kwargs["action"], "publish-pr")
        self.assertIs(action.call_args.kwargs["data"]["auto_merge"], False)
