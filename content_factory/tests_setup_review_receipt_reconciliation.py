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


class AbandonedSetupUpdateTests(SimpleTestCase):
    def setUp(self):
        from . import website_abandoned_update as abandoned
        self.module = abandoned
        self.candidate = abandoned.Candidate(str(uuid4()), str(uuid4()), str(uuid4()), {
            "candidate_sha": "b" * 40, "candidate_branch": "review/site", "visual_revision": "visual",
            "draft_revision": "draft", "default_sha": "a" * 40}, "d" * 64)
        self.proof = {**self.candidate.identity(), "status": "verified_no_child", "claim_attempt": 1,
                      "claimed_at": "2026-11-30T16:01:02.000Z"}
        self.run = SimpleNamespace(pk=3, run_id=self.candidate.source_run_id, workflow="article_system_setup")
        self.user = SimpleNamespace(pk=5, is_active=True)
        self.site = SimpleNamespace(pk=uuid4(), generation=1, authorized_by_id=5, organization=SimpleNamespace(pk=9))
        self.request = SimpleNamespace(user=self.user, data=self.candidate.public())
        self.view = abandoned.WebsiteAbandonedUpdateView()

    def mock(self, owner, name, **kwargs):
        item = patch.object(owner, name, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def test_accepted_failed_child_uses_scoped_recovery_and_returns_the_same_offer(self):
        from . import website_unapplied_feedback as feedback

        m = self.module
        offer = {**self.candidate.public(), "kind": feedback.KIND}
        self.run.result = {"component_feedback_latest_batch": {"revisionRunId": "failed-child"}}
        self.mock(m, "_resolve_run", return_value=(SimpleNamespace(organization=self.site.organization), self.run, None))
        self.mock(m.visual, "bound_site", return_value=(self.site, {}))
        self.mock(m, "user_may_use_organization", return_value=True)
        recover = self.mock(feedback, "recover", side_effect=[offer, None])
        self.assertEqual(self.view.get(self.request, self.run.run_id).data, {"recovery": offer})
        self.request.data = offer
        self.assertEqual(self.view.post(self.request, self.run.run_id).data, {"recovery": None, "status": "cleared"})
        self.assertEqual(recover.call_args.kwargs["submitted"], offer)

    def test_active_shared_member_can_recover_terminal_feedback_in_the_bound_startup(self):
        from . import website_unapplied_feedback as feedback

        m = self.module
        self.user.pk = self.site.authorized_by_id + 1
        self.run.result = {"component_feedback_latest_batch": {"revisionRunId": "failed-child"}}
        self.mock(m, "_resolve_run", return_value=(SimpleNamespace(organization=self.site.organization), self.run, None))
        self.mock(m.visual, "bound_site", return_value=(self.site, {}))
        workspace = object()
        shared = self.mock(m.membership, "shared_workspace", return_value=workspace)
        member = self.mock(m.membership, "has_membership", return_value=True)
        offer = {**self.candidate.public(), "kind": feedback.KIND}
        recover = self.mock(feedback, "recover", side_effect=[offer, None])
        self.assertEqual(self.view.get(self.request, self.run.run_id).data["recovery"], offer)
        self.request.data = offer
        self.assertEqual(self.view.post(self.request, self.run.run_id).data["status"], "cleared")
        shared.assert_called_with(self.site.organization)
        member.assert_called_with(self.user, workspace)
        for active, current_workspace, admitted in ((True, workspace, False), (False, workspace, True), (True, None, True)):
            with self.subTest(active=active, workspace=current_workspace, admitted=admitted):
                self.user.is_active, shared.return_value, member.return_value = active, current_workspace, admitted
                self.assertEqual(self.view.get(self.request, self.run.run_id).status_code, 403)
                self.assertEqual(self.view.post(self.request, self.run.run_id).status_code, 403)
        self.assertEqual(recover.call_count, 2)

    def test_batch_status_recognizes_only_an_exact_historically_misclassified_setup_child(self):
        from django.db.models import Q
        from . import article_review_feedback as feedback, vibe_marketing_views as views

        batch = {"id": self.candidate.batch, "sourceRunId": self.run.run_id,
                 "revisionRunId": self.candidate.identity()["child_run_id"], "status": "running"}
        self.run.organization_id = self.site.organization.pk
        self.run.github_repo = "fixture/site"
        manager = self.mock(views.ContentFactoryRun, "objects")
        manager.filter.return_value.exists.return_value = True
        self.assertEqual(feedback.setup_batch_state(self.run, batch)["status"], "failed")
        self.assertEqual(manager.filter.call_args.args, (Q(workflow="article_system_setup") | Q(
            workflow="direct_generate", status="failed", current_step="apply_setup_review_feedback",
            run_request__workflow="article_system_setup", result__workflow="article_system_setup",
        ),))
        query = manager.filter.call_args.kwargs
        self.assertEqual(query["run_id"], batch["revisionRunId"])
        self.assertEqual(query["run_request__source_run_id"], self.run.run_id)
        self.assertEqual(query["run_request__feedback_batch_id"], batch["id"])
        self.assertEqual(query["organization_id"], self.run.organization_id)
        self.assertEqual(feedback.setup_batch_state(self.run, {**batch, "revisionRunId": "unrelated"})["status"], "running")
        self.assertEqual(manager.filter.call_count, 1)

    def test_terminal_recovery_keeps_comment_body_and_rolls_back_to_verified_review(self):
        from contextlib import nullcontext
        from . import website_unapplied_feedback as feedback

        offer = {**self.candidate.public(), "kind": feedback.KIND}
        identity = {**self.candidate.identity(), "kind": feedback.KIND}
        proof = {**identity, "outcomes": [{"commentId": str(uuid4()), "status": "unaddressed", "summary": "Saved"}]}
        outcome = proof["outcomes"][0]
        latest = {"id": offer["batchId"], "revisionRunId": identity["child_run_id"], "status": "running"}
        self.run.result = {"component_feedback_latest_batch": latest, "article_review_updates": {"old": {"status": "accepted"}}}
        self.site.configuration_version = 2
        operation = Mock(state="failed")
        candidate = offer, identity, self.candidate.source, operation
        self.mock(feedback, "_candidate", return_value=candidate)
        self.mock(feedback, "verify_repository_head")
        self.mock(feedback, "verify_review_ref")
        remote_proof = self.mock(feedback, "_proof", return_value=proof)
        self.mock(feedback, "contract_for", return_value={})
        self.mock(feedback, "authority_guard", return_value=nullcontext(self.site))
        self.mock(self.module, "require_feedback_reviewer")
        manager = self.mock(feedback.ContentFactoryRun, "objects")
        manager.select_for_update.return_value.get.return_value = self.run
        comment = Mock(status="submitted", body="remove this component", context={"previous": "value"}, pk=outcome["commentId"])
        self.mock(feedback, "_restorable_comments", return_value=([comment], {str(comment.pk): outcome}))
        feedback.recover(self.run, self.site, self.user, submitted=offer)
        self.assertEqual(remote_proof.call_args.kwargs["close"], proof)
        self.assertEqual((comment.status, comment.batch_id, comment.body), ("draft", "", "remove this component"))
        self.assertEqual(comment.context, {"previous": "value", "reviewOutcome": outcome})
        saved = manager.filter.return_value.update.call_args.kwargs["result"]
        self.assertEqual(saved["article_review_updates"], self.run.result["article_review_updates"])
        self.assertEqual(saved["component_feedback_latest_batch"],
                         {**latest, "revisionRunId": None, "status": "failed", "outcomes": [outcome]})
        self.run.result = saved
        feedback.recover(self.run, self.site, self.user, submitted=offer)
        self.assertEqual(remote_proof.call_count, 2)

    def test_worker_proof_and_close_reject_moved_identity_or_unverifiable_claim(self):
        from . import vibe_marketing_views as views
        m = self.module
        self.mock(views, "_content_factory_remote_config", return_value={"enabled": True, "base_url": "https://fixture.test"})
        self.mock(views, "_content_factory_headers", return_value={})
        response = Mock(status_code=200)
        call = self.mock(m.http_client, "request", return_value=response)
        response.json.return_value = self.proof
        proof = m._proof(self.candidate)
        self.assertEqual(call.call_args.args[0], "GET")
        self.assertEqual(call.call_args.kwargs["params"], {"batch_id": self.candidate.batch})
        with self.assertRaises(m.WebsiteAuthorityError):
            m._proof(self.candidate, close=proof)
        response.json.return_value = {**self.proof, "status": "closed_no_effects"}
        self.assertEqual(m._proof(self.candidate, close=proof), proof)
        self.assertEqual(call.call_args.kwargs["json"], proof)
        self.assertEqual(m._proof(self.candidate), proof)
        with self.assertRaises(m.WebsiteAuthorityError):
            m._proof(self.candidate, close={**proof, "claimed_at": "2026-11-30T16:00:59Z"})
        for field, value in {"status": "running", "original_run_id": str(uuid4()), "batch_id": str(uuid4()),
                "child_run_id": "different", "client_request_id": "other", "visual_revision": "moved",
                "draft_revision": "other", "default_sha": "d"*40, "candidate_sha": "e"*40,
                "claim_attempt": True, "claimed_at": "invalid"}.items():
            with self.subTest(field=field), self.assertRaises(m.WebsiteAuthorityError):
                response.json.return_value = {**self.proof, field: value}
                m._proof(self.candidate)
        response.status_code = 404
        with self.assertRaises(m.WebsiteAuthorityError) as exc:
            m._proof(self.candidate)
        self.assertEqual(exc.exception.status, 503)

    def test_advertising_is_read_only_and_submit_closes_before_local_cancel(self):
        m = self.module
        self.mock(m, "_resolve_run", return_value=(SimpleNamespace(organization=self.site.organization), self.run, None))
        self.mock(m.visual, "bound_site", return_value=(self.site, {}))
        self.mock(m, "user_may_use_organization", return_value=True)
        self.mock(m, "_has_reservation", return_value=True)
        recorded = self.mock(m, "_recorded", return_value=False)
        self.mock(m, "_candidate", return_value=self.candidate)
        self.mock(m, "verify_repository_head")
        self.mock(m, "verify_review_ref")
        closed = {}
        steps = []

        def verify(candidate, *, close=None):
            steps.append("inspect" if close is None else "close")
            return closed

        self.mock(m, "_proof", side_effect=verify)
        retire = self.mock(m, "_retire", side_effect=lambda *args: steps.append("cancel"))
        self.assertEqual(self.view.get(self.request, self.run.run_id).data["recovery"], self.candidate.public())
        self.assertEqual(steps, ["inspect"])
        self.request.data["previewRevision"] = "obsolete"
        self.assertEqual(self.view.post(self.request, self.run.run_id).status_code, 409)
        self.assertEqual(steps, ["inspect"])
        self.request.data = self.candidate.public()
        self.assertEqual(self.view.post(self.request, self.run.run_id).data, {"recovery": None, "status": "cleared"})
        self.assertEqual(steps, ["inspect", "inspect", "close", "cancel"])
        recorded.return_value = True
        self.assertEqual(self.view.post(self.request, self.run.run_id).data["status"], "cleared")
        self.assertEqual(retire.call_count, 1)
        self.user.pk = 6
        self.assertEqual(self.view.post(self.request, self.run.run_id).status_code, 403)
        self.assertEqual(len(steps), 4)

    def test_digest_changes_after_comment_or_anchor_edit_and_refuses_claimed_comment(self):
        m = self.module
        self.run.domain = "fixture.test"
        self.run.github_repo = "fixture/site"
        self.mock(m, "scoped_run_contract", return_value={"website_connection_id": str(self.site.pk),
            "connection_generation": 1, "repository_id": 8})
        rows = self.mock(m.VibeMarketingComponentComment.objects, "filter")
        comment = SimpleNamespace(id=uuid4(), status="draft", batch_id="", component_id="heading",
            component_type="text", body="Change the title", anchor={}, selector="h1", context={})
        rows.return_value.order_by.return_value = [comment]
        digest = m._draft_digest(self.run, self.candidate.source, lock=False)
        self.assertIsNotNone(digest)
        comment.body = "Change the subtitle"
        self.assertNotEqual(m._draft_digest(self.run, self.candidate.source, lock=False), digest)
        comment.body, comment.anchor = "Change the title", {"selector": "h2"}
        self.assertNotEqual(m._draft_digest(self.run, self.candidate.source, lock=False), digest)
        comment.status = "submitted"
        self.assertIsNone(m._draft_digest(self.run, self.candidate.source, lock=False))

    def test_locked_recheck_refuses_draft_change_after_worker_closure(self):
        m = self.module
        self.mock(m, "contract_for", return_value={})
        self.mock(m, "authority_guard", return_value=nullcontext(self.site))
        self.mock(m, "_require_owner")
        self.mock(m, "_recorded", return_value=False)
        self.mock(m.OrganizationContentConfig.objects, "get")
        self.site.operations = Mock()
        self.mock(m.ContentFactoryRun.objects, "select_for_update")
        self.mock(m, "_candidate", return_value=None)
        cancel = self.mock(m, "cancel_operation")
        with self.assertRaises(m.WebsiteAuthorityError):
            m._retire(self.site, self.run, self.user, self.candidate, self.proof)
        cancel.assert_not_called()

    def test_legacy_candidate_requires_exact_attempt_preview_quiescent_worker_and_draft(self):
        m = self.module
        c = self.candidate
        site, run = self.site, self.run
        site.repository_id, site.installation_id, site.configuration_version = 9, 10, 3
        site.branch, site.app_root, site.blockers = "main", "site", []
        site.operations = Mock()
        op = SimpleNamespace(pk=c.operation_id)
        site.operations.filter.return_value.first.return_value = op
        run.result = {"branch_name": c.source["candidate_branch"], "component_feedback_latest_batch": {
            "id": c.batch, "sourceRunId": run.run_id, "revisionRunId": None, "status": "failed"}}
        op.payload = {"attempt": 1, "workflow": run.workflow, "branch": "main", "app_root": "site", "installation_id": 10,
            "repository_id": 9, "original_connection_generation": 1, "configuration_revision": 3, "deletion_epoch": 0,
            "client_request_id": "review-" + c.batch, "review_update_operation_id": c.batch, "source_run_id": run.run_id,
            "expected_source_sha": c.source["default_sha"], "setup_review_candidate_v1": c.source,
            "request_digest": c.draft_digest}
        op.receipt = {"status": "dispatch_reconciliation_pending", "dispatch_outcome": "unknown", "remote_outcome_unknown": True}
        preview = {"kind": "exact", "source_sha": c.source["default_sha"], "candidate_sha": c.source["candidate_sha"],
            "revision": c.source["visual_revision"]}
        self.mock(m.visual, "recoverable", return_value=True)
        self.mock(m.visual, "visual_for", return_value=(preview, site))
        self.mock(m.visual, "has_editor_assets", return_value=True)
        self.mock(m, "owner_receipt", return_value=None)
        self.mock(m, "scoped_run_contract", return_value={"expected_source_sha": c.source["default_sha"], "operation_id": str(uuid4())})
        digest = self.mock(m, "_draft_digest", return_value=c.draft_digest)
        effects = self.mock(m, "_has_local_effects", return_value=False)
        self.assertEqual(m._candidate(run, site), c)
        site.operations.filter.assert_called_with(action="workflow", state="running", generation=1,
            idempotency_key=f"{site.pk}:workflow:review-{c.batch}")
        for fields, change in ((op.payload, {"attempt": 2}), (op.payload, {"app_root": "other"}),
                (op.payload, {"repository_id": 1}), (op.payload, {"run_id": "existing-child"}),
                (op.payload, {"configuration_revision": 4}), (op.receipt, {"dispatch_outcome": "started"}),
                (preview, {"revision": "different"}), (run.result, {"branch_name": "other"}),
                (run.result, {"article_system_setup": {"draft_pr_url": "https://fixture.test/pull/1"}}),
                (run.result, {"article_review_updates": {c.batch: {"status": "accepted"}}})):
            with self.subTest(change=change), patch.dict(fields, change):
                self.assertIsNone(m._candidate(run, site))
        effects.return_value = True
        self.assertIsNone(m._candidate(run, site))
        effects.return_value, digest.return_value = False, "changed"
        self.assertIsNone(m._candidate(run, site))

    def test_only_an_empty_cancellation_can_record_receipt(self):
        m = self.module
        c = self.candidate
        self.mock(m, "contract_for", return_value={})
        self.mock(m, "authority_guard", return_value=nullcontext(self.site))
        self.mock(m, "_require_owner")
        self.mock(m, "_recorded", return_value=False)
        self.mock(m.OrganizationContentConfig.objects, "get")
        self.site.operations, self.site.blockers = Mock(), []
        self.mock(m.ContentFactoryRun.objects, "select_for_update").return_value.get.return_value = self.run
        self.mock(m, "_candidate", return_value=c)
        followup = SimpleNamespace(payload={"cancel_run_ids": [], "stop_preview_run_ids": [],
            "cancelled_child_operation_ids": [], "cancelled_operation_id": c.operation_id},
            receipt={"remote_effects": []}, save=Mock())
        cancel = self.mock(m, "cancel_operation", return_value=followup)
        with patch.dict(followup.payload, {"cancel_run_ids": [self.run.run_id]}), self.assertRaises(m.WebsiteAuthorityError):
            m._retire(self.site, self.run, self.user, c, self.proof)
        followup.save.assert_not_called()
        m._retire(self.site, self.run, self.user, c, self.proof)
        self.assertEqual(cancel.call_args.kwargs["data"]["operation_id"], c.operation_id)
        followup.save.assert_called_once_with(update_fields=["payload"])
        audit = followup.payload[m.AUDIT_KEY]
        self.assertEqual((audit["run_id"], audit["draft_digest"], audit["review"]), (self.run.run_id, c.draft_digest, c.public()))

    def test_chat_owner_facade_resolves_both_url_forms(self):
        from django.urls import resolve

        for slash in ("", "/"):
            route = resolve(f"/api/v1/my-startup/vibe-marketing/runs/{self.run.run_id}/setup-preview/abandoned-update{slash}")
            self.assertTrue(issubclass(route.func.view_class, self.module.WebsiteAbandonedUpdateView))
            self.assertTrue(route.url_name.startswith("my-startup-"))

    def test_unreserved_failure_is_retryable_but_unproven_reservation_blocks(self):
        m = self.module
        self.mock(m, "_resolve_run", return_value=(SimpleNamespace(organization=self.site.organization), self.run, None))
        present = self.mock(m, "_has_reservation", return_value=False)
        self.mock(m.visual, "bound_site", return_value=(self.site, {}))
        self.mock(m, "user_may_use_organization", return_value=True)
        self.mock(m, "_candidate", return_value=None)
        self.user.pk = self.site.authorized_by_id + 1
        reply = self.view.get(self.request, self.run.run_id)
        self.assertEqual((reply.status_code, reply.data), (200, {"recovery": None}))
        present.return_value = True
        self.assertEqual(self.view.get(self.request, self.run.run_id).status_code, 403)
        self.user.pk = self.site.authorized_by_id
        self.assertEqual(self.view.get(self.request, self.run.run_id).status_code, 409)
