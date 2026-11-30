"""Verified legacy setup receipts survive retries and reconcile only their own edits."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase
from django.utils import timezone

from . import reconciliation, service_views
from .editorial_run_state import EditorialRunConflict
from .run_revision_child_admission import reviewed_update_child_id


class SetupReviewReceiptTests(SimpleTestCase):
    def setUp(self):
        site = SimpleNamespace(pk=uuid4(), generation=2, organization_id=42, repository_id=77,
            organization=SimpleNamespace(domain="fixture.test"), github_repo="fixture/site", branch="main",
            app_root="website", configuration_version=3)
        self.batch = "setup-review-operation"
        self.key = "review-" + self.batch
        self.comment = str(uuid4())
        self.candidate = {"candidate_sha": "b" * 40, "candidate_branch": "cf-review/recorded", "visual_revision": "visual",
                          "draft_revision": "draft", "default_sha": "a" * 40}
        op = SimpleNamespace(pk=uuid4(), action="workflow", state="running", generation=2, connection=site, save=Mock())
        self.operation = op
        self.binding = {"website_connection_id": str(site.pk), "connection_generation": 2, "repository_id": 77}
        self.contract = {**self.binding, "operation_id": str(op.pk), "operation_attempt": 1, "deletion_epoch": 0,
            "client_request_id": self.key, "branch": site.branch, "app_root": site.app_root,
            "configuration_revision": site.configuration_version, "expected_source_sha": "a" * 40,
            "setup_review_candidate_v1": self.candidate}
        self.entry = {"status": "submitted", "revisionRunId": None, "commentIds": [self.comment], "dispatchContract": self.contract}
        self.source = SimpleNamespace(pk=1, run_id="source-draft", organization_id=42, domain=site.organization.domain,
            github_repo=site.github_repo, workflow="article_system_setup", run_request=self.binding,
            result={"article_review_updates": {self.batch: self.entry}, "component_feedback_latest_batch": {
                "id": self.batch, "status": "submitted", "revisionRunId": None}})
        self.child_id = reviewed_update_child_id(self.source.run_id, self.batch, setup=True)
        op.payload = {"workflow": "article_system_setup", "repository_id": site.repository_id, "branch": site.branch,
            "app_root": site.app_root, "configuration_revision": site.configuration_version, "attempt": 1,
            "deletion_epoch": 0, "expected_source_sha": "a" * 40, "setup_review_candidate_v1": self.candidate,
            "client_request_id": self.key, "review_update_operation_id": self.batch, "source_run_id": self.source.run_id}
        self.fields = {**self.contract, "source_run_id": self.source.run_id, "source_setup_run_id": self.source.run_id,
                       "feedback_batch_id": self.batch, "review_update_operation_id": self.batch}

    def test_exact_dispatch_rehydrates_candidate_and_rejects_changed_parent_receipt(self):
        with patch.object(reconciliation.ContentFactoryRun.objects, "filter") as runs:
            runs.return_value.first.return_value = self.source
            with patch("content_factory.website_connections.scoped_run_contract", return_value=self.binding):
                self.assertEqual(reconciliation._setup_review_dispatch(self.operation),
                                 (self.source, self.entry, self.child_id, self.fields))
                self.entry["dispatchContract"] = {**self.contract, "expected_source_sha": "c" * 40}
                self.assertIsNone(reconciliation._setup_review_dispatch(self.operation))

    def test_sparse_worker_snapshot_cannot_drop_or_introduce_review_authority(self):
        self.assertEqual(service_views._merge_django_owned_run_request(self.fields, {}), self.fields)
        self.assertNotIn("setup_review_candidate_v1", service_views._merge_django_owned_run_request({}, self.fields))
        with self.assertRaises(EditorialRunConflict):
            service_views._merge_django_owned_run_request(self.fields, {"setup_review_candidate_v1": {"default_sha": "c" * 40}})

    def test_only_deterministic_scoped_child_can_rehydrate_first_worker_snapshot(self):
        worker = {**self.binding, "operation_id": str(self.operation.pk), "operation_attempt": 1, "deletion_epoch": 0,
            "client_request_id": self.key, "domain": self.source.domain, "github_repo": self.source.github_repo,
            "workflow": self.source.workflow}
        with patch("content_factory.website_models.WebsiteConnectionOperation.objects.select_related") as query, \
             patch.object(reconciliation, "_setup_review_dispatch", return_value=(self.source, self.entry, self.child_id, self.fields)):
            query.return_value.filter.return_value.first.return_value = self.operation
            self.assertEqual(service_views._legacy_setup_review_worker_request("ordinary-setup", worker), {})
            query.assert_not_called()
            self.assertEqual(service_views._legacy_setup_review_worker_request(self.child_id, worker), self.fields)
            self.assertEqual(service_views._legacy_setup_review_worker_request("setup-review-" + "c" * 36, worker), {})
            self.assertEqual(service_views._legacy_setup_review_worker_request(self.child_id,
                {**worker, "operation_attempt": 2}), {})

    def test_no_work_reopens_only_submitted_comments_and_preserves_newer_batch(self):
        newer = {"id": "newer-review", "status": "running", "revisionRunId": "newer-child"}
        self.source.result["component_feedback_latest_batch"] = newer
        with patch("content_factory.website_connections.authority_guard", return_value=nullcontext()), \
             patch.object(reconciliation, "_lock_setup_review_operation", return_value=self.operation), \
             patch.object(reconciliation, "_setup_review_dispatch", return_value=(self.source, self.entry, self.child_id, self.fields)), \
             patch.object(reconciliation.ContentFactoryRun.objects, "filter") as runs, \
             patch("content_factory.models.VibeMarketingComponentComment.objects.filter") as comments:
            runs.return_value.exists.return_value = False
            self.assertTrue(reconciliation._settle_setup_review_no_work(self.operation, {"status": "failed"}, timezone.now()))
            saved = runs.return_value.update.call_args.kwargs["result"]
            self.assertEqual(saved["component_feedback_latest_batch"], newer)
            self.assertEqual(saved["article_review_updates"][self.batch]["status"], "failed")
            comments.assert_called_once_with(run=self.source, id__in=[self.comment], batch_id=self.batch, status="submitted")
            self.assertEqual(comments.return_value.update.call_args.kwargs["status"], "draft")
            runs.return_value.exists.return_value = True
            self.assertFalse(reconciliation._settle_setup_review_no_work(self.operation, {"status": "failed"}, timezone.now()))
            self.assertEqual(comments.call_count, 1)

    def test_adoption_is_bound_to_exact_child_and_restores_candidate_for_existing_child(self):
        child = SimpleNamespace(run_id=self.child_id, run_request={**self.binding, "preserved": True},
            result={}, organization_id=self.source.organization_id, workflow=self.source.workflow,
            domain=self.source.domain, github_repo=self.source.github_repo, save=Mock())
        with patch("content_factory.website_connections.authority_guard", return_value=nullcontext()), \
             patch.object(reconciliation, "_lock_setup_review_operation", return_value=self.operation), \
             patch.object(reconciliation, "_setup_review_dispatch", return_value=(self.source, self.entry, self.child_id, self.fields)), \
             patch.object(reconciliation.ContentFactoryRun.objects, "select_for_update") as runs, \
             patch("content_factory.vibe_marketing_views._create_local_run_authorized", return_value=child) as create, \
             patch("content_factory.website_operations.bind_operation_run") as bind, \
             patch.object(reconciliation, "_update_setup_review_batch") as update:
            runs.return_value.filter.return_value.first.return_value = child
            with self.assertRaises(ValueError):
                reconciliation._adopt_setup_review_child(self.operation, {"run_id": "other-child"})
            create.assert_not_called()
            self.assertIs(reconciliation._adopt_setup_review_child(self.operation, {"run_id": self.child_id}), child)
            self.assertEqual(child.run_request["setup_review_candidate_v1"], self.candidate)
            self.assertTrue(child.run_request["preserved"])
            bind.assert_called_once_with(self.operation, child)
            update.assert_called_once_with(self.source, self.batch, self.entry, status="running", child_id=self.child_id)

    def test_remote_resolution_requires_matching_receipt_and_deterministic_child(self):
        current = {"revision": "draft", "setupPreviewRevision": "visual", "baseCommit": "a" * 40,
                   "candidateCommit": "b" * 40, "sourceRef": "cf-review/recorded"}
        file_status = Mock(status_code=404)
        config = {"enabled": True, "base_url": "https://fixture.test"}
        with patch.object(reconciliation, "_setup_review_dispatch", return_value=(self.source, self.entry, self.child_id, self.fields)), \
             patch.object(reconciliation, "_operation_has_event_owner", return_value=False), \
             patch.object(reconciliation.requests, "get", return_value=file_status), \
             patch("content_factory.vibe_marketing_views._content_factory_remote_config", return_value=config), \
             patch("content_factory.vibe_marketing_views._lookup_content_factory_dispatch_by_key") as key, \
             patch("content_factory.article_review_views.remote_review", return_value=current) as review:
            key.return_value = "unknown", {"key_status": "claimed", "run_id": self.child_id}
            self.assertEqual(reconciliation._lookup_setup_review_child(self.operation, None)[0], "unknown")
            key.return_value = "not_received", {}
            self.assertEqual(reconciliation._lookup_setup_review_child(self.operation, None)[0], "not_received")
            file_status.status_code = 200
            file_status.json.return_value = {"run_id": self.child_id, "workflow": "article_system_setup"}
            self.assertEqual(reconciliation._lookup_setup_review_child(self.operation, None)[0], "unknown")
            review.return_value = {**current, "latestRunId": self.child_id, "revisionRunId": self.child_id}
            self.assertEqual(reconciliation._lookup_setup_review_child(self.operation, None), ("started", {"run_id": self.child_id}))
            key.return_value = "started", {"run_id": "different-child"}
            self.assertEqual(reconciliation._lookup_setup_review_child(self.operation, None)[0], "unknown")
