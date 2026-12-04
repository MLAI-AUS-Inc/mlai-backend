"""Observed dispatch outcomes and honest preparation receipts, without DB/HTTP."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import dispatch_outbox, reconciliation, website_operations, website_prepare
from . import vibe_marketing_views as views
from .website_contract import WebsiteAuthorityError
from .website_models import WebsiteConnectionOperation
from .dispatch_models import ContentFactoryDispatchOutbox


def rows(*, first=None, items=()):
    query = MagicMock()
    for method in ("filter", "exclude", "select_related", "select_for_update", "order_by"):
        getattr(query, method).return_value = query
    query.first.return_value = first
    query.__iter__.side_effect = lambda: iter(items)
    query.__getitem__.return_value = list(items)
    query.exists.return_value = False
    query.update.return_value = 1
    return query


class PrepareRetryReceiptTests(SimpleTestCase):
    def operation(self):
        return SimpleNamespace(pk="prepare", action="prepare", state="running", payload={},
            connection=SimpleNamespace(organization_id=42, capabilities={}),
            receipt={"current_step": "setup"}, next_attempt_at=None, updated_at=timezone.now(), save=Mock())

    def test_transient_budget_exhaustion_stops_promising_automatic_retry(self):
        op = self.operation()
        error = WebsiteAuthorityError("website_prepare_unavailable",
            "Website preparation is temporarily unavailable. It will retry automatically.", retryable=True)
        now = timezone.now()
        for attempt in range(1, 5):
            website_prepare.prepare_failure(op, "setup", error, now=now if attempt < 4 else now + timedelta(hours=24))
            self.assertEqual(op.state, "pending" if attempt < 4 else "needs_attention")
            if attempt < 4:
                self.assertIsNotNone(op.next_attempt_at)
                self.assertIn("retry automatically", op.receipt["message"])
            else:
                self.assertIsNone(op.next_attempt_at)
                self.assertNotIn("automatically", op.receipt["message"])
                self.assertIn("4 attempts", op.receipt["message"])
                self.assertIn("Try again", op.receipt["message"])

    # The founder's host as a lock (the ARTICLES_READY_ON_MERGE_ENABLED kill switch off); tests_website_live_status covers it on.
    @override_settings(ARTICLES_READY_ON_MERGE_ENABLED=False)
    def test_every_terminal_failure_transition_has_no_retry_promise(self):
        for code, step, retryable, limit in (("deployment_source_unverified", "verify", True, 6),
                ("worker_unavailable", "setup", False, 1), ("worker_unavailable", "scan", True, 3)):
            op = self.operation()
            now = timezone.now()
            op.receipt.update(transient_started_at=(now - timedelta(hours=24)).isoformat(),
                deployment_wait_started_at=(now - timedelta(hours=24)).isoformat())
            error = WebsiteAuthorityError(code, "Provider unavailable. It will retry automatically.", retryable=retryable)
            for _ in range(limit):
                website_prepare.prepare_failure(op, step, error, now=now)
            with self.subTest(code=code, retryable=retryable):
                self.assertEqual(op.state, "needs_user" if code == "deployment_source_unverified" else "needs_attention")
                if code == "deployment_source_unverified":
                    self.assertEqual(op.next_attempt_at, now + timedelta(hours=2))
                else:
                    self.assertIsNone(op.next_attempt_at)
                self.assertNotIn("automatically", op.receipt["message"])

    def test_old_terminal_and_unscheduled_receipts_are_sanitized_without_row_writes(self):
        for state in ("needs_attention", "stopped", "cancelled", "running", "pending"):
            op = self.operation()
            op.state = state
            op.receipt = {"current_step": "setup", "status": "working", "step_failures": {"setup": 3},
                "message": "Website preparation is temporarily unavailable. It will retry automatically."}
            stored = deepcopy(op.receipt)
            with self.subTest(state=state):
                summary = website_operations.operation_summary(op)
                self.assertNotIn("automatically", summary["receipt"]["message"])
                self.assertIsNone(summary["nextAttemptAt"])
                self.assertEqual(op.receipt, stored)
                op.save.assert_not_called()

    def test_scheduled_pending_retry_keeps_its_promise(self):
        op = self.operation()
        op.state = "pending"
        op.next_attempt_at = timezone.now() + timedelta(minutes=1)
        op.receipt = {"status": "working", "message": "It will retry automatically."}
        summary = website_operations.operation_summary(op)
        self.assertEqual(summary["receipt"], op.receipt)
        self.assertIsNotNone(summary["nextAttemptAt"])

    def test_terminal_receipt_hides_a_stale_schedule_without_changing_it(self):
        op = self.operation()
        op.state = "needs_attention"
        op.next_attempt_at = timezone.now() + timedelta(minutes=1)
        op.receipt = {"message": "Provider unavailable. It will retry later.", "step_failures": {"setup": "bad"},
            "deployment_attempts": None}
        stored = deepcopy(op.receipt)
        summary = website_operations.operation_summary(op)
        self.assertIsNone(summary["nextAttemptAt"])
        self.assertNotIn("will retry", summary["receipt"]["message"])
        self.assertIsNotNone(op.next_attempt_at)
        self.assertEqual(op.receipt, stored)
        op.save.assert_not_called()


@override_settings(CONTENT_FACTORY_URL="https://worker.example.test", CONTENT_FACTORY_API_KEY="synthetic", IS_LOCAL_ENV=False)
class DispatchObservationTests(SimpleTestCase):
    @staticmethod
    def response(status, body):
        return SimpleNamespace(status_code=status, content=b"synthetic", json=lambda: body)

    def test_setup_reservation_seals_server_scan_source_once_for_dispatch_and_replay(self):
        website = SimpleNamespace(pk="w", generation=2, repository_id=42, installation_id="17", blockers=[],
            operations=rows(), organization_id=7)
        saved = {}

        def reserve(*, idempotency_key, defaults):
            if idempotency_key in saved:
                return saved[idempotency_key], False
            op = SimpleNamespace(pk="op", receipt={}, save=Mock(), **defaults)
            saved[idempotency_key] = op
            return op, True

        def dispatch(scan_id):
            payload = {"client_request_id": "setup-key", "source_scan_run_id": scan_id,
                "expected_source_sha": "f" * 40}
            operation = website_operations.reserve_workflow_operation(website, workflow="article_system_setup",
                payload=payload, pin_setup_source=True)
            return operation, payload

        for scan_id, initial_sha in (("", "a" * 40), ("matching-scan", "a" * 40), ("unknown-scan", None)):
            saved.clear()
            with self.subTest(scan_id=scan_id), \
                    patch("content_factory.website_connections.authority_guard", return_value=nullcontext(website)), \
                    patch.object(WebsiteConnectionOperation.objects, "get_or_create", side_effect=reserve), \
                    patch("content_factory.website_hosted_build.current_scan_source", return_value=initial_sha) as resolve:
                op, payload = dispatch(scan_id)
                resolve.assert_called_once_with(website, scan_run_id=scan_id)
                self.assertEqual(payload.get("expected_source_sha"), initial_sha)
                self.assertEqual(op.payload.get("expected_source_sha"), initial_sha)
                if initial_sha:
                    self.assertIn("payload", op.save.call_args.kwargs["update_fields"])
                resolve.return_value = "b" * 40
                _, repeated = dispatch(scan_id)
                self.assertEqual(repeated, payload)
                self.assertEqual(resolve.call_count, 1)

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True, ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="fixture.test")
    def test_new_enrolled_setup_requires_complete_scan_matching_the_observed_head(self):
        from .website_contract import SetupSourceScanRequired

        sha = "a" * 40
        website = SimpleNamespace(pk="w", generation=2, repository_id=42, installation_id="17", blockers=[],
            operations=rows(), organization_id=7, organization=SimpleNamespace(domain="fixture.test"))
        for scan, observed, created, allowed in (
                (None, sha, True, False), (sha, "b" * 40, True, False),
                (sha, sha, True, True), (None, sha, False, True)):
            payload = {"client_request_id": "k", "source_scan_run_id": "inventory", "expected_source_sha": "c" * 40}

            def reserve(*, defaults, **kwargs):
                self.operation = SimpleNamespace(pk="op", receipt={}, save=Mock(), **defaults)
                return self.operation, created

            def verify(site, expected):
                if expected != observed:
                    raise WebsiteAuthorityError("website_source_changed", "The branch moved.")
                return observed

            with self.subTest(scan=scan, observed=observed, created=created), \
                    patch("content_factory.website_connections.authority_guard", return_value=nullcontext(website)), \
                    patch.object(WebsiteConnectionOperation.objects, "get_or_create", side_effect=reserve), \
                    patch("content_factory.website_connections.verify_repository_head", side_effect=verify), \
                    patch("content_factory.website_hosted_build.current_setup_scan_source", return_value=scan) as select:
                if not created:
                    website.operations.exists.return_value = True
                if allowed:
                    result = website_operations.reserve_workflow_operation(website, workflow="article_system_setup",
                        payload=payload, pin_setup_source=True)
                    self.assertEqual(payload.get("expected_source_sha"), scan)
                    self.assertEqual(result.payload.get("expected_source_sha"), scan)
                    self.assertEqual(select.call_count, 2 if created else 0)
                else:
                    with self.assertRaises(SetupSourceScanRequired) as raised:
                        website_operations.reserve_workflow_operation(website, workflow="article_system_setup",
                            payload=payload, pin_setup_source=True)
                    self.assertEqual(raised.exception.as_dict()["next_action"], "scan")
                    self.assertNotIn("expected_source_sha", payload)
                    self.assertNotIn("operation_id", payload)
                    self.operation.save.assert_not_called()

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True, ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="fixture.test")
    def test_scan_change_after_github_check_or_outage_cannot_bind_the_new_setup(self):
        from .website_contract import SetupSourceScanRequired

        site = SimpleNamespace(pk="w", generation=2, repository_id=42, installation_id="17", blockers=[],
            operations=rows(), organization_id=7, organization=SimpleNamespace(domain="fixture.test"))
        local = {}
        def reserve(*, defaults, **kwargs):
            op = SimpleNamespace(pk="op", receipt={}, save=Mock(), **defaults)
            local["op"] = op
            return op, True

        for outage in (False, True):
            with self.subTest(outage=outage), patch("content_factory.website_connections.authority_guard", return_value=nullcontext(site)), \
                    patch.object(WebsiteConnectionOperation.objects, "get_or_create", side_effect=reserve), \
                    patch("content_factory.website_hosted_build.current_setup_scan_source", side_effect=["a"*40, "b"*40]), \
                    patch("content_factory.website_connections.verify_repository_head", return_value="a"*40) as verify:
                if outage:
                    verify.side_effect = WebsiteAuthorityError("github_source_unavailable", "GitHub unavailable.", retryable=True)
                payload = {"client_request_id": "key"}
                with self.assertRaises(WebsiteAuthorityError if outage else SetupSourceScanRequired) as caught:
                    website_operations.reserve_workflow_operation(site, workflow="article_system_setup", payload=payload, pin_setup_source=True)
                self.assertEqual(caught.exception.authority_code, "github_source_unavailable" if outage else "scan_required")
                self.assertNotIn("expected_source_sha", payload)
                self.assertNotIn("operation_id", payload)
                local["op"].save.assert_not_called()

    def test_missing_source_reaches_founder_response_without_work_or_fake_run(self):
        from .website_contract import SetupSourceScanRequired

        organization = SimpleNamespace(pk=7, domain="fixture.test")
        website = SimpleNamespace(pk="w", generation=2, repository_id=42, github_repo="fixture/site",
            app_root="", branch="main", organization=organization)
        config = SimpleNamespace(website_connection=website, refresh_from_db=Mock())
        with patch("content_factory.p2_foundation.stamp_run_request"), \
                patch.object(views, "authority_guard", return_value=nullcontext(website)), \
                patch.object(website_operations, "reserve_workflow_operation", side_effect=SetupSourceScanRequired()), \
                patch.object(views, "_queue_content_factory_run_authorized") as send, \
                patch.object(views, "_create_local_run") as local:
            with self.assertRaises(SetupSourceScanRequired):
                views._queue_content_factory_run(endpoint="article-system-setup", workflow="article_system_setup",
                    context=SimpleNamespace(organization=organization), config=config, payload={})
            send.assert_not_called()
            local.assert_not_called()

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True)
    def test_only_explicit_canary_domains_require_scan_at_reservation(self):
        from .website_setup_preview import explicitly_enrolled, required
        run = SimpleNamespace(domain="fixture.test", workflow="article_system_setup")
        with override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS=""):
            self.assertTrue(required(run))
            self.assertFalse(explicitly_enrolled(run.domain))
        with override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="other.test"):
            self.assertFalse(required(run))
            self.assertFalse(explicitly_enrolled(run.domain))
        with override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS="fixture.test", ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=False):
            self.assertFalse(explicitly_enrolled(run.domain))

    def test_setup_source_uses_only_the_selected_generations_inventory_and_exact_scan(self):
        from .website_hosted_build import current_scan_source
        source = "a" * 40
        scan = SimpleNamespace(source_sha=source, evidence={"repository_inventory": {"discovery_complete": True}})
        inventory = rows(first=scan)
        website = SimpleNamespace(generation=2, scan_snapshots=inventory)
        with patch("content_factory.website_connections.observed_source_sha", return_value=source):
            self.assertEqual(current_scan_source(website, scan_run_id="selected"), source)
        inventory.filter.assert_any_call(generation=2)
        inventory.exclude.assert_called_once_with(detector_version="github_head")
        inventory.filter.assert_any_call(run_id="selected")
        inventory.filter.assert_any_call(source_sha=source)

    def test_complete_config_inventory_survives_same_source_setup_checkpoint(self):
        from .website_contract import evidence_digest
        from .website_hosted_build import current_setup_scan_source

        sha = "a"*40
        evidence = {"repository_inventory": {"discovery_complete": True, "source_sha": sha}}
        digest = evidence_digest(evidence)
        snapshot = SimpleNamespace(run_id="config:"+digest, fingerprint=digest, evidence=evidence)
        inventory = rows(items=[snapshot])
        site = SimpleNamespace(generation=3, organization_id=17, scan_snapshots=inventory)
        with patch("content_factory.website_hosted_build.current_scan_source", return_value=None), \
                patch("content_factory.website_connections.observed_source_sha", return_value=sha), \
                patch("workflow_runs.models.ContentFactoryRun.objects.filter") as runs, \
                patch("content_factory.website_nested_review.inventory_run_source", return_value=None) as selected:
            self.assertEqual(current_setup_scan_source(site), sha)
            inventory.filter.assert_called_with(generation=3, source_sha=sha, run_id__startswith="config:")
            self.assertIsNone(current_setup_scan_source(site, scan_run_id="foreign"))
            runs.assert_called_once_with(run_id="foreign", organization_id=17)
            selected.return_value = sha
            self.assertEqual(current_setup_scan_source(site, scan_run_id="owned"), sha)
            snapshot.fingerprint = "b"*64
            self.assertIsNone(current_setup_scan_source(site))
            snapshot.fingerprint = digest
            snapshot.evidence = {"repository_inventory": {"discovery_complete": False}}
            self.assertIsNone(current_setup_scan_source(site))

    def test_only_initial_repository_setup_requests_a_source_pin(self):
        company = SimpleNamespace(pk=7, domain="fixture.test")
        website = SimpleNamespace(pk="w", generation=2, repository_id=42, github_repo="fixture/site",
            app_root="", branch="main", organization=company)
        config = SimpleNamespace(website_connection=website, refresh_from_db=Mock())
        context = SimpleNamespace(organization=company)
        with patch("content_factory.p2_foundation.stamp_run_request"), \
                patch.object(views, "authority_guard", return_value=nullcontext(website)), \
                patch.object(website_operations, "reserve_workflow_operation") as reserve, \
                patch.object(website_operations, "bind_operation_run"), \
                patch.object(views, "_queue_content_factory_run_authorized") as send:
            for endpoint, workflow, expected in (("article-system-setup", "article_system_setup", True), ("scan", "repo_scan", False)):
                views._queue_content_factory_run(endpoint=endpoint, workflow=workflow, context=context, config=config, payload={})
                self.assertEqual(reserve.call_args.kwargs.get("pin_setup_source", False), expected)
            reserve.reset_mock()
            views._queue_content_factory_run(endpoint="generate", workflow="article_generation", context=context, config=config,
                payload={"delivery_mode": "content_only", "expected_source_sha": "f" * 40})
            reserve.assert_not_called()
            self.assertNotIn("expected_source_sha", send.call_args.kwargs["payload"])

    def pending_run(self):
        now = timezone.now()
        return SimpleNamespace(pk=12, run_id="saved-key", workflow="article_generation", status="blocked",
            domain="fixture.test", github_repo="fixture/site", organization_id=7, created_at=now - timedelta(minutes=5),
            result={}, run_request={"client_request_id": "saved-key", "dispatch_pending_resolution": True,
                "pending_billing_refund": {"charged_user_id": 4, "actor_id": "mlai_user:4",
                    "article_request": {"client_request_id": "saved-key"}}}, save=Mock())

    def test_real_lookup_maps_each_observed_response(self):
        cases = ((404, {"detail": "client_request_id not found"}, "not_received"),
            (404, {"detail": "Run not found"}, "unknown"),
            (200, {"key_status": "failed", "error": "worker_queue_unavailable"}, "received_not_started"),
            (200, {"key_status": "failed", "error": "backend_rejected:run_cancelled"}, "rejected"),
            (200, {"key_status": "dispatched", "run_id": "actual-child"}, "started"),
            (200, ["malformed"], "unknown"),
            (200, {"key_status": "claimed"}, "unknown"), (403, {}, "unknown"),
            (422, {}, "unknown"), (500, {}, "unknown"))
        for status, body, expected in cases:
            with self.subTest(status=status, body=body), patch.object(views.http_client, "get", return_value=self.response(status, body)):
                outcome, observed = views._lookup_content_factory_dispatch_by_key(views._content_factory_remote_config(), "saved-key")
            self.assertEqual(outcome, expected)
            if status == 200 and isinstance(body, dict) and body.get("error"):
                self.assertEqual(observed["error"], body["error"])

    def test_real_poll_lookup_failure_and_refund_chain_preserves_original_spend(self):
        from .models import ContentFactoryJob
        from roo.models import Ledger
        from roo.services import PointsService
        for status, body, outcome, code in (
            (404, {"detail": "client_request_id not found"}, "not_received", "dispatch_child_missing"),
            (200, {"key_status": "failed", "error": "worker_queue_unavailable"}, "received_not_started", "received_not_started")):
            run = self.pending_run()
            user = get_user_model()(pk=4, is_active=True)
            spend = SimpleNamespace(id=20, delta_microroo=-6_000_000)
            with self.subTest(outcome=outcome), ExitStack() as stack:
                stack.enter_context(patch.object(views.http_client, "get", return_value=self.response(status, body)))
                stack.enter_context(patch.object(views.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()))
                stack.enter_context(patch.object(views.ContentFactoryRun.objects, "select_for_update", return_value=rows(first=run)))
                stack.enter_context(patch.object(views.ContentFactoryRun.objects, "filter", return_value=rows(items=[run])))
                stack.enter_context(patch.object(get_user_model().objects, "filter", return_value=rows(first=user)))
                stack.enter_context(patch.object(Ledger.objects, "filter", return_value=rows(first=spend)))
                stack.enter_context(patch.object(ContentFactoryJob.objects, "filter", return_value=rows()))
                refund = stack.enter_context(patch.object(PointsService, "refund", return_value=(SimpleNamespace(id=21), True)))
                self.assertIs(views._resolve_dispatch_token_run(run), run)
                self.assertIs(views._resolve_dispatch_token_run(run), run)
            self.assertEqual(run.status, "failed")
            self.assertEqual(run.result.get("dispatch_outcome"), outcome)
            self.assertEqual(run.result["error_code"], code)
            self.assertEqual(run.result["dispatch_confirmed_absent"], outcome == "not_received")
            self.assertFalse(run.run_request["dispatch_pending_resolution"])
            self.assertTrue(run.result["dispatch_refund_processed"])
            self.assertEqual(run.run_request["roo_points_billing_status"], "refunded")
            refund.assert_called_once()
            self.assertEqual(refund.call_args.kwargs["delta"], 6)
            self.assertEqual(refund.call_args.kwargs["idempotency_key"], "content_factory:refund:saved-key")
            if outcome == "received_not_started":
                self.assertEqual(run.error, "Content Factory received this request but couldn't start it (worker_queue_unavailable). Any Roo points charged are being refunded — try again when ready.")
                self.assertNotIn("never received", run.error)
            else:
                self.assertIn("did not receive", run.error)

    def test_unknown_lookup_never_fails_the_run_or_releases_a_refund(self):
        for status, body in ((404, {"detail": "Run not found"}), (403, {}), (422, {}), (500, {}),
                (200, {"key_status": "claimed"})):
            run = self.pending_run()
            with self.subTest(status=status, body=body), patch.object(views.http_client, "get", return_value=self.response(status, body)):
                self.assertIsNone(views._resolve_dispatch_token_run(run))
            run.save.assert_not_called()
            self.assertEqual(run.status, "blocked")
            self.assertTrue(run.run_request["dispatch_pending_resolution"])

    def test_no_work_receipts_keep_the_existing_grace_window(self):
        for status, body in ((404, {"detail": "client_request_id not found"}),
                (200, {"key_status": "failed", "error": "worker_queue_unavailable"})):
            run = self.pending_run()
            run.created_at = timezone.now()
            with self.subTest(status=status), patch.object(views.http_client, "get", return_value=self.response(status, body)):
                self.assertIsNone(views._resolve_dispatch_token_run(run))
            run.save.assert_not_called()

    def test_restart_reconciliation_keeps_the_actual_failure_outcome(self):
        for status, body, outcome, code in (
            (404, {"detail": "client_request_id not found"}, "not_received", "dispatch_child_missing"),
            (200, {"key_status": "failed", "error": "worker_queue_unavailable"}, "received_not_started", "received_not_started"),
            (200, {"key_status": "failed", "error": "backend_rejected:run_cancelled"}, "rejected", "dispatch_rejected")):
            original = self.pending_run()
            original.result = {"restart_receipt": {"state": "pending", "client_request_id": "saved-key"}}
            def query(**kwargs):
                return rows(items=[original]) if "result__restart_receipt__state" in kwargs else rows()
            with self.subTest(outcome=outcome), patch.object(views.http_client, "get", return_value=self.response(status, body)), \
                    patch.object(reconciliation.ContentFactoryRun.objects, "filter", side_effect=query), \
                    patch.object(reconciliation.ContentFactoryRun.objects, "select_for_update", return_value=rows(first=original)), \
                    patch.object(reconciliation.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()):
                self.assertEqual(reconciliation._reconcile_restart_receipts(limit=20, now=timezone.now()), 1)
            receipt = original.result["restart_receipt"]
            self.assertEqual(receipt["state"], "failed")
            self.assertEqual(receipt["reused_authorization"], "released")
            self.assertFalse(receipt["charged"])
            self.assertEqual(receipt["error_code"], code)
            self.assertEqual(receipt.get("dispatch_outcome"), outcome)
            self.assertNotIn("refund", receipt["message"])
            if outcome == "received_not_started":
                self.assertIn("received this request but couldn't start", receipt["message"])
                self.assertIn("worker_queue_unavailable", receipt["message"])

    def test_missing_request_identity_is_unknown(self):
        with patch.object(views.http_client, "get") as network:
            self.assertEqual(reconciliation._lookup_orphan_child(SimpleNamespace(payload={}))[0], "unknown")
        network.assert_not_called()

    def test_received_failure_reason_uses_existing_bounded_secret_redaction(self):
        error = "Queue unavailable\nBearer sensitive-fixture-token token=sensitive-fixture-value " + "x" * 400
        code, message = dispatch_outbox.dispatch_failure_details("received_not_started", {"error": error})
        self.assertEqual(code, "received_not_started")
        self.assertIn("Queue unavailable", message)
        self.assertIn("[redacted]", message)
        self.assertNotIn("sensitive-fixture-token", message)
        self.assertNotIn("sensitive-fixture-value", message)
        self.assertLess(len(message), 450)

    def test_orphan_reconciliation_records_received_failure_and_refunds_original_spend(self):
        from .models import ContentFactoryJob
        from roo.models import Ledger
        from roo.services import PointsService
        user = get_user_model()(pk=4, is_active=True)
        organization = SimpleNamespace(pk=7, domain="fixture.test")
        op = SimpleNamespace(pk="operation", action="workflow", state="running", updated_at=timezone.now(), receipt={},
            payload={"client_request_id": "saved-key"},
            connection=SimpleNamespace(organization_id=7, organization=organization), save=Mock())
        spend = SimpleNamespace(id=20, user=user, delta_microroo=-6_000_000, created_by_slack_id="mlai_user:4")
        writes = []
        def update(**values):
            writes.append(values)
            op.state, op.receipt = values.get("state", op.state), values.get("receipt", op.receipt)
            return 1
        changed = rows()
        changed.update.side_effect = update
        def operations(**kwargs):
            if "pk" in kwargs:
                return changed
            return rows(items=[op]) if "state__in" in kwargs else rows()
        body = {"key_status": "failed", "error": "worker_queue_unavailable"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(views.http_client, "get", return_value=self.response(200, body)))
            stack.enter_context(patch.object(reconciliation.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()))
            stack.enter_context(patch.object(WebsiteConnectionOperation.objects, "filter", side_effect=operations))
            stack.enter_context(patch.object(WebsiteConnectionOperation.objects, "select_for_update", return_value=rows(first=op)))
            stack.enter_context(patch.object(ContentFactoryDispatchOutbox.objects, "filter", return_value=rows()))
            stack.enter_context(patch.object(views.ContentFactoryRun.objects, "filter", return_value=rows()))
            stack.enter_context(patch.object(Ledger.objects, "filter", return_value=rows(first=spend)))
            stack.enter_context(patch.object(ContentFactoryJob.objects, "filter", return_value=rows()))
            refund = stack.enter_context(patch.object(PointsService, "refund", return_value=(SimpleNamespace(id=21), True)))
            self.assertEqual(reconciliation._reconcile_orphan_operations(limit=20, now=timezone.now()), {"failed_orphan_receipts": 1})
        self.assertEqual(writes[0]["receipt"]["reason_code"], "received_not_started")
        self.assertEqual(op.receipt["dispatch_outcome"], "received_not_started")
        self.assertIn("worker_queue_unavailable", op.receipt["message"])
        self.assertNotIn("never received", op.receipt["message"])
        self.assertFalse(op.receipt["refund_pending"])
        self.assertTrue(op.receipt["refund_settled"])
        refund.assert_called_once()
        self.assertEqual(refund.call_args.kwargs["delta"], 6)

    def test_exhausted_outbox_keeps_distinct_no_work_outcomes(self):
        row = SimpleNamespace(client_request_id="saved-key", payload={"request": {}})
        for status, body, code in (
            (404, {"detail": "client_request_id not found"}, "dispatch_never_received"),
            (200, {"key_status": "failed", "error": "worker_queue_unavailable"}, "received_not_started"),
            (200, {"key_status": "failed", "error": "backend_rejected:run_cancelled"}, "dispatch_rejected")):
            with self.subTest(code=code), patch.object(views.http_client, "get", return_value=self.response(status, body)):
                self.assertEqual(dispatch_outbox._resolve_exhausted_dispatch(row), ("failed", code, ""))
