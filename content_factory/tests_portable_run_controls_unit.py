"""Actual control/poll seams with synthetic persistence; no DB or network."""
from contextlib import nullcontext
from datetime import timedelta
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import vibe_marketing_views as views
from .portable_drafts import portable_run_control_allowed
from .website_contract import WebsiteAuthorityError


def draft_run():
    return SimpleNamespace(
        pk=1, run_id="synthetic-paid-draft", domain="publisher.example", github_repo="",
        workflow="article_generation", status="failed", current_step="plan_article",
        error="Original corpus diagnostic", approval_state="not_required", resume_available=True,
        run_request={"delivery_mode": "content_only", "delivery_mode_confirmed": True,
                     "roo_points_ledger_id": "synthetic-charge", "roo_points_cost": 6},
        result={"failure": {"code": "CORPUS_INCOMPLETE"}},
        save=Mock(), refresh_from_db=Mock(),
    )


class PortableRunControlTests(SimpleTestCase):
    def test_editorial_controls_use_original_intent_and_reject_authority_claims(self):
        run = draft_run()
        for action in ("resume", "cancel", "deny", "revise", "regenerate-image", "regenerate-images"):
            self.assertTrue(portable_run_control_allowed(run, action, {}))
        for action in ("approve", "publish-pr", "promote-bundle", "merge-publish-pr", "retry-preview-quality", "unknown"):
            self.assertFalse(portable_run_control_allowed(run, action, {}))
        for payload in (
            {"deliveryMode": "publish_code"}, {"github_repo": "other/site"},
            {"domain": "other.example"}, {"connectionGeneration": 3},
            {"result": {"defaultPublishTargetId": "native"}},
            {"result": {"connection_id": "fbc09c73-e449-4c43-88ea-385b249a7a20"}},
        ):
            with self.subTest(payload=payload):
                self.assertFalse(portable_run_control_allowed(run, "resume", payload))
        run.run_request["connection_generation"] = 3
        self.assertFalse(portable_run_control_allowed(run, "resume", {}))
        run.run_request["website_connection_id"] = "fbc09c73-e449-4c43-88ea-385b249a7a20"
        self.assertFalse(portable_run_control_allowed(run, "resume", {}))
        run.run_request = {"delivery_mode": "content_only"}
        self.assertFalse(portable_run_control_allowed(run, "resume", {}))

    def test_actual_portable_resume_dispatches_without_repository_guard(self):
        run = draft_run()
        original = deepcopy(run.run_request)
        response = SimpleNamespace(status_code=202, content=b"{}", json=lambda: {"status": "queued", "run_id": run.run_id})
        with patch.object(views.ContentFactoryRun.objects, "filter") as query, \
                patch.object(views, "scoped_run_contract", side_effect=AssertionError("No website authority")), \
                patch.object(views, "_content_factory_remote_config", return_value={"enabled": True, "base_url": "https://factory.example"}), \
                patch.object(views, "_content_factory_headers", return_value={}), \
                patch.object(views.http_client, "post", return_value=response) as post:
            query.return_value.first.return_value = run
            result = views._call_content_factory_run_action(run_id=run.run_id, action="resume", payload={"request_source": "synthetic"})
        self.assertEqual(result["status"], "queued")
        self.assertEqual(post.call_args.args[0], f"https://factory.example/api/runs/{run.run_id}/resume")
        self.assertEqual(post.call_args.kwargs["json"], {"request_source": "synthetic"})
        self.assertEqual(run.run_request, original)

    def test_bound_or_promoted_dispatch_keeps_repository_guard(self):
        for action, changes, payload in (
            ("resume", {"website_connection_id": "fbc09c73-e449-4c43-88ea-385b249a7a20", "connection_generation": 2}, {}),
            ("publish-pr", {}, {}), ("resume", {}, {"delivery_mode": "publish_code"}),
        ):
            run = draft_run()
            run.run_request.update(changes)
            with self.subTest(action=action, changes=changes, payload=payload), \
                    patch.object(views.ContentFactoryRun.objects, "filter") as query, \
                    patch.object(views, "scoped_run_contract", side_effect=WebsiteAuthorityError("website_connection_required", "Reconnect.")), \
                    patch.object(views.http_client, "post") as post:
                query.return_value.first.return_value = run
                result = views._call_content_factory_run_action(run_id=run.run_id, action=action, payload=payload)
                self.assertEqual(result["content_factory_status_code"], 409)
                self.assertFalse(result["allowed"])
                post.assert_not_called()

    def control(self, run, response):
        context = SimpleNamespace(organization=SimpleNamespace(domain=run.domain))
        request = SimpleNamespace(headers={}, data={}, user=SimpleNamespace(pk=7))
        with patch.object(views, "_resolve_context_or_response", return_value=(context, None)), \
                patch.object(views, "get_object_or_404", return_value=run), \
                patch.object(views, "_run_belongs_to_context", return_value=True), \
                patch.object(views, "_get_config", return_value=SimpleNamespace()), \
                patch.object(views, "_setup_blocked_response_for_generation", return_value=None), \
                patch.object(views, "founder_actor_id_for_user", return_value="synthetic-actor"), \
                patch.object(views, "_call_content_factory_run_action", return_value=response), \
                patch.object(views, "_remote_response_write_guard", return_value=nullcontext()), \
                patch.object(views, "_serialize_run", side_effect=lambda value, **kw: {"status": value.status}):
            return views.VibeMarketingRunControlView.post.__wrapped__(views.VibeMarketingRunControlView(), request, run.run_id, "resume")

    def test_rejected_controls_never_become_queued_or_change_original_paid_intent(self):
        for rejection in (
            {"status": "blocked", "allowed": False, "code": "website_connection_required", "detail": "Reconnect.", "content_factory_status_code": 409},
            {"error": "Worker unavailable", "content_factory_status_code": 503},
            {"status": "noop", "message": "No resumable required step."},
            {"status": "action_pending", "error": "Lost resume response", "content_factory_transport_error": True},
        ):
            run = draft_run()
            original = deepcopy(run.run_request)
            with self.subTest(rejection=rejection):
                response = self.control(run, rejection)
                self.assertIn(response.status_code, (409, 502, 503))
                self.assertEqual(run.status, "failed")
                self.assertEqual(run.error, "Original corpus diagnostic")
                self.assertEqual(run.run_request, original)
                run.save.assert_not_called()

    def test_real_queued_acknowledgement_updates_status_without_rebilling(self):
        run = draft_run()
        original = deepcopy(run.run_request)
        response = self.control(run, {"status": "queued", "run_id": run.run_id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(run.status, "queued")
        self.assertEqual(run.run_request, original)
        run.save.assert_called_once()

    def test_portable_poll_accepts_safe_snapshot_and_preserves_version_fence(self):
        run = draft_run()
        run.result = {"generation": 1, "state_version": 3}
        snapshot = {"workflow": "confirmed_topic", "domain": run.domain, "status": "failed", "generation": 1, "state_version": 3}
        with patch.object(views, "scoped_run_contract", side_effect=AssertionError("No repository guard")), \
                patch.object(views.transaction, "atomic", side_effect=lambda: nullcontext()), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as query, \
                patch.object(views, "_sync_local_run_from_remote_locked", return_value=run) as sync:
            query.return_value.get.return_value = run
            self.assertIs(views._sync_local_run_from_remote(run, snapshot), run)
            sync.assert_called_once_with(run, snapshot)
            sync.reset_mock()
            self.assertIs(views._sync_local_run_from_remote(run, {**snapshot, "state_version": 2}), run)
            sync.assert_not_called()

    def test_portable_poll_cannot_adopt_website_delivery_from_worker(self):
        run = draft_run()
        with patch.object(views, "scoped_run_contract", side_effect=WebsiteAuthorityError("website_connection_required", "Reconnect.")), \
                patch.object(views, "_sync_local_run_from_remote_locked") as sync:
            self.assertIs(views._sync_local_run_from_remote(run, {"result": {"pr_url": "https://github.com/example/site/pull/1"}}), run)
            sync.assert_not_called()


class ReverifiedDraftTests(SimpleTestCase):
    """A failed setup scan may leave a paid article blocked, even after verification."""

    def setUp(self):
        from uuid import uuid4
        from .website_connections import contract_for
        run = self.run_row = draft_run()
        run.workflow, run.status, run.current_step = "confirmed_topic", "blocked", "blocked"
        run.resume_available = False
        run.github_repo, run.organization_id = "example/site", 42
        run.created_at = run.updated_at = None
        run.acceptance_summary = {}
        run.steps = SimpleNamespace(all=lambda: [])
        run.result = {"error_code": "ARTICLE_SYSTEM_SETUP_REQUIRED", "repair_status": "failed",
                      "precondition_status": "precondition_failed", "blocking_reason_code": "verified_target_required",
                      "next_action": "retry_scan", "retry_available": True, "repair_error": "Scan failed.",
                      "auto_recovery_state": {"exhausted": True}}
        site = self.site = SimpleNamespace(pk=uuid4(), generation=4, repository_id=89, branch="main",
            app_root="", github_repo=run.github_repo, organization=SimpleNamespace(domain=run.domain),
            organization_id=42, verified_sha="a" * 40, blockers=[], operations=Mock())
        self.op = SimpleNamespace(pk=uuid4(), state="running", action="workflow", generation=4,
            payload={"attempt": 1, "run_id": run.run_id}, save=Mock())
        site.operations.filter.return_value.first.return_value = self.op
        run.run_request = {**contract_for(site), "expected_source_sha": site.verified_sha,
            "connection_target_id": "articles", "operation_id": str(self.op.pk), "operation_attempt": 1,
            "deletion_epoch": 0, "roo_points_billing_status": "charged", "roo_points_ledger_id": "42",
            "roo_points_cost": 6, "delivery_mode": "review_draft", "client_request_id": "article-1",
            "topic": "The original draft",
            "editorial_admission": {"run_id": run.run_id}}
        self.config = SimpleNamespace(website_connection=site, default_publish_target_id="articles")
        self.proof = self.enterContext(patch("content_factory.activation.integration_evidence",
            return_value={"verified": True}))
        self.spend = self.enterContext(patch("content_factory.billing_lineage.original_article_spend_for_run"))
        self.spend.return_value.service_refunds.exists.return_value = False
        lookup = self.enterContext(patch("content_factory.models.OrganizationContentConfig.objects.select_related"))
        lookup.return_value.filter.return_value.first.return_value = self.config

    def test_current_website_proof_offers_same_run_without_writing_worker_status(self):
        from .run_user_resume import project_reverified_draft
        run = self.run_row
        projected = project_reverified_draft(run)
        self.assertTrue(projected.resume_available)
        self.assertEqual(views._compact_result_for_run(projected)["next_action"], "resume_article")
        self.assertEqual(projected.status, "blocked")
        self.assertFalse(run.resume_available)
        self.assertEqual(run.result["next_action"], "retry_scan")
        run.save.assert_not_called()
        self.spend.assert_called_once_with(run)
        card = views._serialize_article_draft(run, written_keys={})
        self.assertEqual(card["actionKind"], "resume")
        self.assertTrue(card["resumeAvailable"])
        self.assertFalse(card["restartAvailable"])
        self.assertEqual(card["runId"], run.run_id)

    def test_scope_changes_and_refunds_keep_resume_unavailable(self):
        from .run_user_resume import original_draft_ready
        run = self.run_row
        for key, value in (("expected_source_sha", "b" * 40), ("branch", "other"),
                           ("connection_target_id", "other"), ("connection_generation", 5),
                           ("operation_attempt", 3), ("website_connection_id", "other"),
                           ("roo_points_billing_status", "refunded"), ("pending_billing_refund", True)):
            with self.subTest(key=key), patch.dict(run.run_request, {key: value}):
                self.assertFalse(original_draft_ready(run))
        for changed in ({"restart_child_run_id": "new"}, {"repair_status": "running"},
                        {"recovery": {"state": "pending"}}, {"retry_available": False}):
            with self.subTest(changed=changed), patch.dict(run.result, changed):
                self.assertFalse(original_draft_ready(run))
        with patch.object(self.op, "state", "cancelled"):
            self.assertFalse(original_draft_ready(run))
        with patch.dict(self.op.payload, {"run_id": "other"}):
            self.assertFalse(original_draft_ready(run))
        self.proof.assert_not_called()
        self.proof.return_value = {"verified": False}
        self.assertFalse(original_draft_ready(run))
        self.spend.assert_not_called()
        self.proof.return_value = {"verified": True}
        self.spend.return_value.service_refunds.exists.return_value = True
        self.assertFalse(original_draft_ready(run))
        self.spend.return_value = None
        self.assertFalse(original_draft_ready(run))

    def test_original_attempt_reserved_once_and_payment_rechecked_before_dispatch(self):
        run = self.run_row
        original = deepcopy(run.run_request)
        response = SimpleNamespace(status_code=202, content=b"{}", json=lambda: {"status": "queued", "run_id": run.run_id})
        with patch.object(views.ContentFactoryRun.objects, "filter") as rows, \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.website_connections.authority_guard", side_effect=lambda *a, **kw: nullcontext(self.site)), \
                patch.object(views, "authority_guard", side_effect=lambda *a, **kw: nullcontext(self.site)), \
                patch("content_factory.website_connections.extend_owner_operation_contract"), \
                patch("content_factory.website_operations.WebsiteConnectionOperation.objects.select_for_update") as ops, \
                patch.object(views, "_content_factory_remote_config", return_value={"enabled": True, "base_url": "https://factory.example"}), \
                patch.object(views, "_content_factory_headers", return_value={}), \
                patch.object(views.http_client, "post", return_value=response) as post:
            rows.return_value.first.return_value = locked.return_value.get.return_value = run
            ops.return_value.get.return_value = self.op
            for _ in range(2):
                result = views._call_content_factory_run_action(run_id=run.run_id, action="resume", workflow=run.workflow, payload={})
                self.assertEqual(result["status"], "queued")
                self.assertEqual(post.call_args.args[0], f"https://factory.example/api/runs/{run.run_id}/resume")
                self.assertEqual(post.call_args.kwargs["json"]["operation_attempt"], 2)
                self.assertEqual(run.run_request, {**original, "operation_attempt": 2})
            self.spend.return_value.service_refunds.exists.return_value = True
            result = views._call_content_factory_run_action(run_id=run.run_id, action="resume", workflow=run.workflow, payload={})
            self.assertEqual(result["content_factory_status_code"], 409)
            self.assertEqual(post.call_count, 2)

    def test_only_a_matching_queued_article_acknowledgement_clears_block(self):
        run = self.run_row
        original = deepcopy(run.run_request)
        for response in ({"status": "blocked", "repair_redriven": True, "content_factory_status_code": 200},
                         {"status": "queued", "run_id": "different"},
                         {"status": "queued", "run_id": run.run_id, "recovery_claimed": True}):
            with self.subTest(response=response):
                self.assertEqual(PortableRunControlTests.control(self, run, response).status_code, 409)
                self.assertEqual(run.status, "blocked")
                run.save.assert_not_called()
        response = PortableRunControlTests.control(self, run, {"status": "queued", "run_id": run.run_id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(run.status, "queued")
        self.assertNotIn("precondition_status", run.result)
        self.assertEqual(run.run_request, original)

    def test_retired_child_attempt_is_fenced_and_only_a_new_parent_attempt_can_run(self):
        from .website_operations import validate_operation, advance_workflow_attempt
        run, op, site = self.run_row, self.op, self.site
        run.run_request["run_id"] = run.run_id
        run.result.update(scan_run_id="repair", repair_run_id="repair")
        op.payload.update(attempt=2, resume_pending=True)
        op.receipt = {"remote_outcome_unknown": False}
        child = SimpleNamespace(run_id="repair", workflow="repo_scan", run_request={
            **run.run_request, "run_id": "repair", "operation_attempt": 2,
            "scan_purpose": "setup_repair", "blocked_article_run_ids": [run.run_id],
            "scaffold_if_missing": False, "auto_setup_preview": False,
        })
        def lookup(**filters):
            return SimpleNamespace(first=lambda: run if filters["run_id"] == run.run_id else child)
        with patch.object(views.ContentFactoryRun.objects, "filter", side_effect=lookup), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.website_connections.authority_guard", return_value=nullcontext(site)) as guard, \
                patch("content_factory.website_operations.WebsiteConnectionOperation.objects.select_for_update") as ops:
            ops.return_value.get.return_value = op
            locked.return_value.get.return_value = run
            with self.assertRaises(WebsiteAuthorityError):
                validate_operation(site, run.run_request)
            with self.assertRaises(WebsiteAuthorityError):
                advance_workflow_attempt(child)
            op.save.assert_not_called()
            for bad in ({"operation_id": "wrong"}, {"blocked_article_run_ids": ["other"]},
                        {"operation_attempt": 3}, {"connection_generation": 1}, {"scaffold_if_missing": True}):
                with patch.dict(child.run_request, bad), self.assertRaises(WebsiteAuthorityError):
                    validate_operation(site, run.run_request, draft_resume_id=run.run_id)
            with patch.dict(op.receipt, remote_outcome_unknown=True), self.assertRaises(WebsiteAuthorityError):
                validate_operation(site, run.run_request, draft_resume_id=run.run_id)
            self.assertIs(validate_operation(site, run.run_request, draft_resume_id=run.run_id), op)
            self.assertEqual(advance_workflow_attempt(run)["operation_attempt"], 3)
            self.assertEqual(guard.call_args.kwargs["draft_resume_id"], run.run_id)
            self.assertEqual(advance_workflow_attempt(run)["operation_attempt"], 3)
            self.assertEqual(child.run_request["operation_attempt"], 2)
            self.assertEqual(run.run_request["roo_points_ledger_id"], "42")

    def test_owner_resume_retires_stopped_scan_then_checks_current_authority_before_dispatch(self):
        from . import website_views
        from .website_operations import validate_operation
        run, op, site = self.run_row, self.op, self.site
        run.run_request["run_id"] = run.run_id
        run.result.update(scan_run_id="repair", repair_run_id="repair")
        op.payload.update(attempt=2, resume_pending=True)
        op.receipt = {"remote_outcome_unknown": True}
        child = SimpleNamespace(run_id="repair", workflow="repo_scan", status="cancelled", run_request={
            **run.run_request, "run_id": "repair", "operation_attempt": 2, "scan_purpose": "setup_repair",
            "blocked_article_run_ids": [run.run_id], "scaffold_if_missing": False, "auto_setup_preview": False,
        })
        context = SimpleNamespace(organization=site.organization)
        request = SimpleNamespace(headers={}, data={}, user=SimpleNamespace(pk=7))
        reply = SimpleNamespace(status_code=202, content=b"{}", json=lambda: {"status": "queued", "run_id": run.run_id})
        guards = []

        def lookup(**filters):
            return SimpleNamespace(first=lambda: run if filters["run_id"] == run.run_id else child)

        def guard(payload, *, action, draft_resume_id=None):
            guards.append((action, payload["operation_attempt"], draft_resume_id))
            validate_operation(site, payload, draft_resume_id=draft_resume_id)
            return nullcontext(site)

        def stub(target, name, **kwargs):
            return self.enterContext(patch.object(target, name, **kwargs))

        stub(website_views, "_context", return_value=(context, self.config, None))
        stub(website_views, "authority_guard", side_effect=guard)
        self.enterContext(patch("content_factory.website_connections.authority_guard", side_effect=guard))
        self.enterContext(patch("content_factory.website_goal_audit.observe_owner_http"))
        ops = self.enterContext(patch("content_factory.website_operations.WebsiteConnectionOperation.objects.select_for_update"))
        ops.return_value.get.return_value = op
        stub(views.ContentFactoryRun.objects, "filter", side_effect=lookup)
        stub(views.ContentFactoryRun.objects, "select_for_update").return_value.get.return_value = run
        stub(views, "_resolve_context_or_response", return_value=(context, None))
        stub(views, "get_object_or_404", return_value=run)
        stub(views, "_run_belongs_to_context", return_value=True)
        self.config.github_repo = run.github_repo
        stub(views, "_get_config", return_value=self.config)
        stub(views, "_article_capabilities_for_context", return_value={"canGenerateArticle": True})
        stub(views, "founder_actor_id_for_user", return_value="synthetic-actor")
        stub(views, "authority_guard", side_effect=guard)
        stub(views, "_serialize_run", side_effect=lambda value, **kw: {"status": value.status})
        stub(views, "_content_factory_remote_config", return_value={"enabled": True, "base_url": "https://factory.example"})
        stub(views, "_content_factory_headers", return_value={})
        post = stub(views.http_client, "post", return_value=reply)
        view = views.VibeMarketingRunControlView()
        self.assertEqual(view.post(request, run_id=run.run_id, action="resume").status_code, 409)
        post.assert_not_called()
        op.save.assert_not_called()
        op.receipt["remote_outcome_unknown"] = False
        guards.clear()
        response = view.post(request, run_id=run.run_id, action="resume")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(guards[0], ("read", 1, run.run_id))
        self.assertIn(("setup", 3, None), guards)
        self.assertEqual(guards[-1], ("read", 3, None))
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["operation_attempt"], 3)
        self.assertEqual(run.status, "queued")
        self.assertEqual(child.status, "cancelled")

    def test_intermediate_manual_claim_does_not_close_the_resumed_operation(self):
        from .website_operations import observe_workflow_status, validate_operation
        run, op = self.run_row, self.op
        op.connection_id = self.site.pk
        op.payload.update(attempt=3, resume_pending=True)
        op.receipt = {}
        run.run_request.update(run_id=run.run_id, operation_attempt=3)
        run.result["precondition_resume_claim"] = {
            "owner": "manual:example", "claimed_at": timezone.now().isoformat(), "scan_run_id": None}
        snapshot = {"run_request": run.run_request, "status": "blocked", "result": run.result}
        with patch("content_factory.website_operations.WebsiteConnectionOperation.objects.select_for_update") as ops, \
                patch.object(views.ContentFactoryRun.objects, "filter") as rows:
            rows.return_value.first.return_value = run
            ops.return_value.filter.return_value.first.return_value = op
            observe_workflow_status(run, snapshot)
            op.save.assert_not_called()
            self.assertTrue(op.payload["resume_pending"])
            run.result.pop("precondition_resume_claim")
            validate_operation(self.site, {**run.run_request, "status": "queued"})
            run.status = "queued"
            observe_workflow_status(run, {**snapshot, "status": "queued"})
            self.assertEqual(op.state, "running")
            self.assertFalse(op.payload["resume_pending"])
            # A real rollback without the claim must still close that attempt.
            op.payload["resume_pending"] = True
            run.status = "blocked"
            observe_workflow_status(run, snapshot)
            self.assertEqual(op.state, "blocked")
            self.assertFalse(op.payload["resume_pending"])

    def test_reverified_draft_rejects_restart_before_and_after_reserving_resume(self):
        run = self.run_row
        context = SimpleNamespace(organization=SimpleNamespace(pk=run.organization_id))
        with patch.object(views, "_reserve_article_start_connection") as reserve:
            _, error = views._restart_article_run(run=run, context=context)
            self.assertEqual(error.status_code, 409)
            reserve.assert_not_called()
        with patch.object(views.transaction, "atomic", side_effect=nullcontext), \
                patch.object(views.Organization.objects, "select_for_update"), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked:
            current = deepcopy(run)
            locked.return_value.get.return_value = current
            for stage in ("verified", "reserved", "queued"):
                if stage == "reserved":
                    current.run_request["operation_attempt"] = 3
                if stage == "queued":
                    current.status = "queued"
                with self.subTest(stage=stage):
                    response = views._reserve_article_restart(
                        run=run, context=context, payload={}, receipt={"state": "pending"})
                    self.assertEqual(response.status_code, 409)
                    current.save.assert_not_called()
                    self.assertNotIn("restart_receipt", current.result)

    @override_settings(ARTICLES_REGISTRY_REFUNDS_ENABLED=True)
    def test_only_recent_matching_parent_resume_defers_refund_and_restart(self):
        from . import no_delivery_refunds as refunds
        now, run = timezone.now(), self.run_row
        run.created_at = now - timedelta(days=3)
        self.proof.return_value = {"verified": False}
        self.spend.return_value.idempotency_key = "original-spend"
        self.spend.return_value.delta_microroo = -6000000
        def pending(**query):
            self.assertEqual(query["pk"], self.op.pk)
            self.assertEqual(query["connection_id"], self.site.pk)
            self.assertEqual(query["connection__organization_id"], run.organization_id)
            self.assertEqual(query["generation"], self.site.generation)
            self.assertEqual(query["state"], "running")
            self.assertEqual(query["action"], "workflow")
            self.assertEqual(query["payload__run_id"], run.run_id)
            self.assertIs(query["payload__resume_pending"], True)
            return SimpleNamespace(exists=lambda: query["payload__attempt"] == 3 and query["updated_at__gte"] <= now)

        with patch("content_factory.website_models.WebsiteConnectionOperation.objects.filter", side_effect=pending) as ops, \
                patch.object(refunds, "_delivery", return_value=False), \
                patch.object(refunds, "_original_spend", return_value=self.spend.return_value):
            # The child owns attempt two. Its pending flag cannot hold a refund.
            self.assertEqual(refunds.refund_decision(run, now=now)["action"], "refund")
            ops.assert_not_called()
            run.run_request["operation_attempt"] = 3
            self.assertEqual(refunds.refund_decision(run, now=now)["why"], "dispatch_unresolved")
            self.assertTrue(views._draft_recovery_blocks_restart(run))
            self.assertEqual(refunds.refund_decision(run, now=now + timedelta(minutes=16))["action"], "refund")
