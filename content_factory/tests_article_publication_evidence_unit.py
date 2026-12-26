"""Publication-purpose and original-charge regressions without DB or network."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from . import vibe_marketing_views as views  # Load decorated production paths before patching DB boundaries.


class ArticleCancellationSettlementTests(SimpleTestCase):
    def setUp(self):
        from workflow_runs.models import ContentFactoryRun
        lookup = self.enterContext(patch.object(ContentFactoryRun.objects, "filter"))
        lookup.return_value.first.return_value = None
        from hashlib import sha256
        from .website_failure_contract import canonical_bytes
        self.run = SimpleNamespace(pk=12, run_id="paid-article", organization_id=7, domain="fixture.test",
            workflow="article_generation", github_repo="fixture/site", status="blocked", current_step="verify_static",
            approval_state="not_required", resume_available=False, error="structure rejected", steps=Mock(), save=Mock(),
            acceptance_summary={}, verification_summary={}, run_request={
                "client_request_id": "original-charge", "website_connection_id": "connection-7", "connection_generation": 3,
                "github_repo": "fixture/site", "repository_id": 19, "expected_source_sha": "a" * 40,
                "operation_id": "operation-7", "operation_attempt": 2, "deletion_epoch": 0,
                "roo_points_cost": 6, "roo_points_ledger_id": "123"},
            result={"generation": 1, "state_version": 8, "saved_proof": {"sha": "a" * 40},
                "pr_url": "https://github.com/fixture/site/pull/40"})
        self.run.steps.all.return_value = []
        scope = {key: value for key, value in self.run.run_request.items() if not key.startswith("roo_points")}
        self.setup = {"version": 1, "purpose": "setup", "run_id": self.run.run_id, "goal_id": None,
            "scope": scope, "kind": "pr", "state": "observed", "pr_url": self.run.result["pr_url"]}
        self.run.result["publication_evidence_v1"] = self.setup
        self.receipt = {"version": 1, "purpose": "article_cancellation", "run_id": self.run.run_id, "goal_id": None,
            "scope": scope, "generation": 1, "state_version": 9, "outcome": "no_article_effect", "cancelled": True,
            "delivered_value": False, "watermark": {"operation_id": "operation-7", "attempt": 2, "cancelled": True}}
        self.receipt["receipt_id"] = sha256(canonical_bytes(self.receipt)).hexdigest()

    def cancel(self, receipt=None):
        with patch.object(views.transaction, "atomic", return_value=nullcontext()), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as rows, \
                patch.object(views, "_release_cancelled_article_keyword"):
            rows.return_value.get.return_value = self.run
            return views._cancel_local_article_run(run=self.run, organization=SimpleNamespace(pk=7),
                remote_data={"article_cancellation_v1": receipt or self.receipt})

    def test_setup_pr_is_not_article_publication(self):
        from .article_publication_evidence import publication_state
        self.assertEqual(publication_state(self.run), "setup_only")

    def test_source_stop_cannot_refund_an_unresolved_publication_handoff(self):
        from .article_publication_evidence import refund_reconciliation_reason
        self.cancel()
        for fields in ({"publish_handoff_pending": True}, {"publish_handoff_status": "stale"},
                       {"publish_child_run_id": "publisher-child"}, {"promoted_publish_job_id": "publisher-child"}):
            with self.subTest(fields=fields):
                original = deepcopy(self.run.result)
                self.run.result.update(fields)
                self.assertEqual(refund_reconciliation_reason(self.run), "needs_reconciliation")
                self.run.result = original

    def test_cancellation_keeps_original_proof_and_reserves_no_value_refund(self):
        original = deepcopy(self.run.run_request)
        self.cancel()
        self.assertEqual(self.run.status, "cancelled")
        self.assertEqual(self.run.run_request, original)
        self.assertEqual(self.run.result.get("saved_proof"), {"sha": "a" * 40})
        self.assertTrue(self.run.result.get("reconciliation_refund_pending"))
        self.assertEqual(self.run.result.get("article_terminal_refund", {}).get("status"), "pending")

    def test_repeat_cancellation_cannot_erase_settled_refund(self):
        self.run.result.update(article_terminal_refund={"status": "refunded", "refund_ledger_id": "222"},
            reconciliation_refund_pending=False)
        self.cancel()
        self.assertEqual(self.run.result.get("article_terminal_refund"), {"status": "refunded", "refund_ledger_id": "222"})
        self.assertFalse(self.run.result["reconciliation_refund_pending"])

    def reseal(self, receipt):
        from hashlib import sha256
        from .website_failure_contract import canonical_bytes
        receipt = deepcopy(receipt)
        receipt.pop("receipt_id", None)
        receipt["receipt_id"] = sha256(canonical_bytes(receipt)).hexdigest()
        return receipt

    def test_original_identity_version_and_digest_are_required(self):
        from .article_publication_evidence import cancellation_receipt
        cases = [dict(self.receipt, run_id="another-run"), dict(self.receipt, goal_id="another-goal"),
            dict(self.receipt, generation=2), dict(self.receipt, state_version=7),
            dict(self.receipt, watermark={"operation_id": "operation-7", "attempt": 3, "cancelled": True}),
            dict(self.receipt, scope={**self.receipt["scope"], "app_root": ""}),
            dict(self.receipt, scope={**self.receipt["scope"], "repository_id": True})]
        for receipt in cases:
            with self.subTest(receipt=receipt), self.assertRaises(ValueError):
                cancellation_receipt(self.run, {"article_cancellation_v1": self.reseal(receipt)})
        with self.assertRaises(ValueError):
            cancellation_receipt(self.run, {"article_cancellation_v1": {**self.receipt, "receipt_id": "wrong"}})

    def test_useful_draft_article_effect_and_ambiguous_effect_keep_charge(self):
        from .article_publication_evidence import cancellation_result
        original = deepcopy(self.run.result)
        self.run.run_request.update(delivery_mode="content_only", delivery_mode_confirmed=True)
        for changes in ({"content_package": {"content_packaged": True}},
                        {"status": "preview_ready", "preview_content_verified": True, "preview_url": "https://preview.fixture.test"},
                        {"pr_url": "https://github.com/fixture/site/pull/99"},
                        {"publication_evidence_v1": {**self.setup, "purpose": "article"}}):
            with self.subTest(changes=changes):
                self.run.result = {**original, **changes}
                result = cancellation_result(self.run, {"article_cancellation_v1": self.receipt})
                self.assertNotIn("reconciliation_refund_pending", result)
                for key, value in changes.items():
                    self.assertEqual(result[key], value)
        self.run.result = original
        result = cancellation_result(self.run, {"article_cancellation_v1": self.reseal({**self.receipt, "delivered_value": True})})
        self.assertNotIn("reconciliation_refund_pending", result)

    def test_the_founders_stop_never_claims_a_refund_for_a_known_effect(self):
        receipt = self.reseal({**self.receipt, "outcome": "article_effect", "delivered_value": True})
        self.run.run_request["saved_article"] = True
        self.run.result["publication_evidence_v1"] = {**self.setup, "purpose": "article"}
        with patch.object(views.transaction, "atomic", return_value=nullcontext()), \
                patch("founder_articles.runs.kept", return_value=False), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch.object(views.ContentFactoryRun.objects, "prefetch_related") as selected, \
                patch.object(views, "founder_actor_id_for_user", return_value="founder:4"), \
                patch.object(views, "_release_cancelled_article_keyword"), \
                patch.object(views, "_serialize_run", side_effect=lambda run, **kw: {"status": run.status}), \
                patch.object(views, "_call_content_factory_run_action", return_value={"article_cancellation_v1": receipt}) as remote:
            locked.return_value.get.return_value = self.run
            selected.return_value.get.return_value = self.run
            response = views.cancel_run(user=SimpleNamespace(pk=4), context=SimpleNamespace(organization=SimpleNamespace(pk=7)),
                run=self.run, data={})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.run.status, "cancelled")
        remote.assert_called_once()
        self.assertTrue(self.run.result["reconciliation_required"])
        self.assertNotIn("reconciliation_refund_pending", self.run.result)
        self.assertEqual(self.run.result["publication_evidence_v1"]["purpose"], "article")
        self.assertNotIn("artifacts", self.run.steps.exclude.return_value.update.call_args.kwargs)

    def test_only_a_receipt_that_is_not_for_this_run_is_a_conflict(self):
        for answer, conflict in (({"status": "cancelled"}, False), ({"article_cancellation_v1": self.receipt}, False),
                ({"article_cancellation_v1": self.reseal({**self.receipt, "run_id": "another-run"})}, True)):
            with self.subTest(answer=sorted(answer), conflict=conflict):
                self.assertIs(views._article_cancel_receipt_conflict(self.run, answer), conflict)

    def test_an_unexplained_pull_request_never_gives_the_points_back_by_itself(self):
        self.run.result.pop("publication_evidence_v1")
        self.cancel()
        self.assertNotIn("reconciliation_refund_pending", self.run.result)
        self.assertTrue(self.run.result["reconciliation_required"])

    def test_actual_callback_keeps_credit_after_duplicate_and_rejects_wrong_source(self):
        from . import service_views
        before = deepcopy(self.run.run_request)
        with patch.object(service_views.transaction, "atomic", return_value=nullcontext()), \
                patch.object(service_views.ContentFactoryRun.objects, "select_for_update") as rows, \
                patch.object(service_views, "_serialize_content_factory_run", side_effect=lambda run: {"status": run.status}):
            rows.return_value.filter.return_value.first.return_value = self.run
            payload = {"domain": self.run.domain, "status": "cancelled", "result": {"article_cancellation_v1": self.receipt}}
            self.assertEqual(service_views._apply_cancellation_receipt(self.run.run_id, payload).status_code, 200)
            self.run.result["article_terminal_refund"].update(status="refunded", refund_ledger_id="222")
            self.run.result["reconciliation_refund_pending"] = False
            self.assertEqual(service_views._apply_cancellation_receipt(self.run.run_id, payload).status_code, 200)
            wrong = self.reseal({**self.receipt, "scope": {**self.receipt["scope"], "expected_source_sha": "b" * 40}})
            self.assertEqual(service_views._apply_cancellation_receipt(self.run.run_id, {**payload,
                "result": {"article_cancellation_v1": wrong}}).status_code, 409)
        self.assertEqual(self.run.run_request, before)
        self.assertEqual(self.run.result["article_terminal_refund"]["refund_ledger_id"], "222")
        self.assertFalse(self.run.result["reconciliation_refund_pending"])

    def test_worker_snapshot_cannot_invent_or_erase_backend_refund_work(self):
        from .service_views import _merge_django_owned_run_result
        owned = {"article_terminal_refund": {"status": "pending"}, "reconciliation_refund_pending": True,
                 "article_settlement_attempts": 2}
        self.assertEqual(_merge_django_owned_run_result({}, owned), {})
        self.assertEqual(_merge_django_owned_run_result(owned, {"reconciliation_refund_pending": False,
            "article_terminal_refund": {"status": "refunded"}, "article_settlement_attempts": 0}), owned)

    def stopped_without_proof(self):
        """The founder stopped it, and the writer's answer never said whether anything was done."""
        self.run.status, self.run.current_step = "cancelled", "cancelled"
        self.run.updated_at, self.run.reconciled_at = timezone.now() - timedelta(hours=1), None
        self.run.result.update(article_terminal_refund={"status": "stop_required", "paid_obligation": True},
            reconciliation_refund_pending=True)

    def sweep(self, answer, *, times=1):
        """The minute sweep over this one stopped run. Gives how often it settled, the selection and the calls."""
        from . import reconciliation, service_views
        rows = Mock()
        rows.filter.return_value = rows
        rows.order_by.return_value = rows
        rows.__getitem__ = Mock(return_value=[self.run])
        def claim(**changes):
            self.run.result, self.run.reconciled_at = changes["result"], changes["reconciled_at"]
            return 1
        rows.update.side_effect = claim
        with patch.object(reconciliation.ContentFactoryRun.objects, "filter", return_value=rows) as select, \
                patch.object(reconciliation.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch.object(views, "_call_content_factory_run_action", return_value=answer) as remote, \
                patch.object(service_views, "_serialize_content_factory_run", side_effect=lambda run: {"status": run.status}):
            locked.return_value.filter.return_value.first.return_value = self.run
            settled = [reconciliation._settle_stopped_article_runs(limit=10, now=timezone.now()) for _ in range(times)]
        return SimpleNamespace(settled=settled, select=select, remote=remote)

    def test_a_stop_without_proof_is_asked_for_and_then_owes_the_points(self):
        from .article_publication_evidence import expected_article_cancellation
        self.stopped_without_proof()
        swept = self.sweep({"article_cancellation_v1": self.receipt})
        self.assertEqual(swept.settled, [1])
        selection = swept.select.call_args_list[0].kwargs
        self.assertEqual((selection["status"], selection["result__article_terminal_refund__status"]),
            ("cancelled", "stop_required"))
        swept.remote.assert_called_once()
        payload = swept.remote.call_args.kwargs["payload"]
        self.assertEqual(payload["reason"], "article_terminal_no_value")
        self.assertEqual(payload["expected_cancellation_v1"], expected_article_cancellation(self.run))
        self.assertEqual(self.run.status, "cancelled")
        self.assertTrue(self.run.result["reconciliation_refund_pending"])
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "pending")
        self.assertTrue(self.run.result["article_terminal_refund"]["paid_obligation"])
        self.assertEqual(self.run.result["article_settlement_attempts"], 1)

    def test_a_writer_that_never_says_so_is_asked_three_times_and_the_points_stay_owed(self):
        self.stopped_without_proof()
        swept = self.sweep({"status": "unknown"}, times=5)
        self.assertEqual(swept.settled, [0] * 5)
        self.assertEqual(swept.remote.call_count, 3)
        self.assertEqual(self.run.result["article_settlement_status"], "needs_reconciliation")
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "needs_reconciliation")
        self.assertTrue(self.run.result["article_terminal_refund"]["paid_obligation"])
        self.assertTrue(self.run.result["reconciliation_refund_pending"])

    def test_the_sweep_cannot_replace_a_later_refund_receipt(self):
        from . import reconciliation
        self.stopped_without_proof()
        saved = deepcopy({key: getattr(self.run, key) for key in ("pk", "status", "updated_at", "reconciled_at", "result")})
        refunded = {"status": "refunded", "refund_ledger_id": "222"}
        candidates = Mock()
        candidates.filter.return_value = candidates
        candidates.order_by.return_value = candidates
        candidates.__getitem__ = Mock(return_value=[self.run])

        def select(**conditions):
            if "pk" not in conditions:
                return candidates
            saved["result"]["article_terminal_refund"] = deepcopy(refunded)
            saved["result"]["reconciliation_refund_pending"] = False

            def update(**changes):
                if any(saved.get(key) != value for key, value in conditions.items()):
                    return 0
                saved.update(deepcopy(changes))
                return 1

            return SimpleNamespace(update=update)

        with patch.object(reconciliation.ContentFactoryRun.objects, "filter", side_effect=select), \
                patch.object(views, "_call_content_factory_run_action", return_value={}) as remote:
            self.assertEqual(reconciliation._settle_stopped_article_runs(limit=10, now=timezone.now()), 0)
        self.assertEqual(saved["result"]["article_terminal_refund"], refunded)
        self.assertFalse(saved["result"]["reconciliation_refund_pending"])
        self.assertNotIn("article_settlement_attempts", saved["result"])
        remote.assert_not_called()

    def test_worker_can_explain_legacy_setup_link_but_cannot_replace_article_effect(self):
        from .article_publication_evidence import cancellation_result
        self.run.result.pop("publication_evidence_v1")
        payload = {"article_cancellation_v1": self.receipt, "publication_evidence_v1": self.setup}
        result = cancellation_result(self.run, payload)
        self.assertTrue(result["reconciliation_refund_pending"])
        self.run.result["publication_evidence_v1"] = {**self.setup, "purpose": "article", "state": "pending"}
        result = cancellation_result(self.run, payload)
        self.assertEqual(result["publication_evidence_v1"]["purpose"], "article")
        self.assertNotIn("reconciliation_refund_pending", result)

    def test_exact_cf_producer_receipt_cancels_legacy_setup_link_and_queues_original_charge(self):
        import json
        from pathlib import Path
        from . import service_views
        fixture = json.loads((Path(__file__).parent / "test_fixtures/article-cancellation-no-value-v1.json").read_text())
        original = fixture["original_request"]
        self.run.run_id = original["run_id"]
        self.run.run_request = {**original, "roo_points_cost": 6, "roo_points_ledger_id": "123"}
        self.run.result = {"generation": 0, "state_version": 1, "pr_url": fixture["setup_publication"]["pr_url"],
            "pr_number": 40, "article_system_setup": {"setup_run_id": "setup-child"}}
        with patch.object(service_views.transaction, "atomic", return_value=nullcontext()), \
                patch.object(service_views.ContentFactoryRun.objects, "select_for_update") as rows, \
                patch.object(service_views, "_serialize_content_factory_run", side_effect=lambda run: {"status": run.status}):
            rows.return_value.filter.return_value.first.return_value = self.run
            response = service_views._apply_cancellation_receipt(self.run.run_id,
                {"domain": self.run.domain, "status": "cancelled", "result": fixture["cancellation_response"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.run.status, "cancelled")
        self.assertTrue(self.run.result["reconciliation_refund_pending"])
        self.assertEqual(self.run.result["article_terminal_refund"]["cancellation_receipt_id"],
            "4b45413e5b0a6633e1ac930c915835763dfe7b0e620747f10e1445b36b7061d4")
        self.assertEqual(self.run.run_request["client_request_id"], "paid-original-request")
        self.assertEqual(self.run.run_request["roo_points_ledger_id"], "123")

    def test_planned_review_marker_alone_does_not_claim_useful_delivery(self):
        from .article_publication_evidence import useful_delivery
        self.run.current_step = "await_review"
        self.run.result["review_surface_kind"] = "component_live_preview"
        self.assertFalse(useful_delivery(self.run))

    def test_publication_metadata_cannot_persist_credentials_or_external_links(self):
        from .article_publication_evidence import cancellation_result
        for change in ({"github_token": "synthetic-secret"}, {"pr_url": "https://github.com/fixture/site/pull/40?token=synthetic-secret"},
                       {"pr_url": "https://example.test/other/pull/40"}, {"setup_run_id": "x" * 256}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cancellation_result(self.run, {"article_cancellation_v1": self.receipt,
                    "publication_evidence_v1": {**self.setup, **change}})

    def test_internal_publish_package_and_silent_fallback_are_not_delivered_value(self):
        from .article_publication_evidence import cancellation_result
        self.run.run_request.update(delivery_mode="publish_code", delivery_mode_confirmed=True,
            resolved_delivery_mode="content_only")
        self.run.acceptance_summary = {"content_packaged": True}
        self.run.result["content_package"] = {"content_packaged": True}
        result = cancellation_result(self.run, {"article_cancellation_v1": self.receipt})
        self.assertTrue(result["reconciliation_refund_pending"])

    def test_worker_snapshot_cannot_replace_original_payment_request_key(self):
        from .service_views import _merge_django_owned_run_request
        from .editorial_run_state import EditorialRunConflict
        self.assertEqual(_merge_django_owned_run_request({"client_request_id": "paid-original"}, {}),
            {"client_request_id": "paid-original"})
        with self.assertRaises(EditorialRunConflict):
            _merge_django_owned_run_request({"client_request_id": "paid-original"}, {"client_request_id": "new-key"})

    def test_the_writer_is_told_which_article_is_meant_and_nothing_is_made_up(self):
        from .article_publication_evidence import expected_article_cancellation
        self.run.run_request = {"client_request_id": "kept-draft", "github_repo": "", "topic": "Original draft"}
        self.assertEqual(expected_article_cancellation(self.run), {"version": 1, "run_id": "paid-article",
            "goal_id": None, "scope": {"client_request_id": "kept-draft", "github_repo": ""}})
        del self.run.run_request["github_repo"]
        self.assertEqual(expected_article_cancellation(self.run)["scope"], {"client_request_id": "kept-draft"})

    def test_stall_deadline_with_unknown_effect_never_calls_legacy_failure_refund(self):
        from . import reconciliation, service_views
        from .article_publication_evidence import expected_article_cancellation
        self.run.status = "running"
        self.run.updated_at = timezone.now() - timedelta(minutes=20)
        self.run.result["reconciliation_recovery"] = {"requested_at": (timezone.now() - timedelta(minutes=10)).isoformat()}
        receipt = self.reseal({**self.receipt, "outcome": "unknown", "delivered_value": None})
        with patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch.object(reconciliation.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch.object(reconciliation.ContentFactoryRun.objects, "filter") as rows, \
                patch.object(reconciliation.requests, "post", return_value=SimpleNamespace(status_code=202,
                    json=lambda: {"article_cancellation_v1": receipt})) as remote, \
                patch.object(reconciliation, "_finalize_run_failure") as fail, \
                patch.object(service_views, "_serialize_content_factory_run", side_effect=lambda run: {"status": run.status}):
            locked.return_value.filter.return_value.first.return_value = self.run
            rows.return_value.update.return_value = 1
            outcome = reconciliation.recover_stalled_run(self.run, base_url="https://worker.fixture.test", headers={}, now=timezone.now())
        fail.assert_not_called()
        self.assertEqual(remote.call_args.kwargs["json"]["expected_cancellation_v1"], expected_article_cancellation(self.run))
        self.assertEqual(outcome, "cancelled_stalled")
        self.assertEqual(self.run.status, "cancelled")
        self.assertTrue(self.run.result["reconciliation_required"])
        self.assertNotIn("reconciliation_refund_pending", self.run.result)

    def stalled_stop_store(self, attempts=0):
        self.run.status = "running"
        self.run.updated_at = timezone.now()
        self.run.result["article_stop_attempts"] = attempts
        saved = deepcopy({key: getattr(self.run, key) for key in ("pk", "status", "updated_at", "result")})

        def select(**conditions):
            expected = deepcopy(conditions)

            def update(**changes):
                if any(saved.get(key) != value for key, value in expected.items()):
                    return 0
                saved.update(deepcopy(changes))
                return 1

            return SimpleNamespace(update=update)

        return saved, select

    def test_overlapping_stalled_stops_claim_only_one_attempt_without_renewing_heartbeat(self):
        from . import reconciliation
        saved, select = self.stalled_stop_store()
        duplicate = []

        def stop(*args, **kwargs):
            if not duplicate:
                duplicate.append("in_flight")
                duplicate[0] = reconciliation._stop_stalled_article(self.run,
                    base_url="https://worker.fixture.test", headers={}, now=timezone.now())
            return SimpleNamespace(status_code=202, json=lambda: {})

        with patch.object(reconciliation.ContentFactoryRun.objects, "filter", side_effect=select), \
                patch.object(reconciliation.requests, "post", side_effect=stop) as remote:
            outcome = reconciliation._stop_stalled_article(self.run,
                base_url="https://worker.fixture.test", headers={}, now=timezone.now())
        self.assertEqual(outcome, "recovery_unconfirmed")
        self.assertEqual(duplicate, ["callback_won"])
        remote.assert_called_once()
        self.assertEqual(saved["result"]["article_stop_attempts"], 1)
        self.assertEqual(saved["updated_at"], self.run.updated_at)

    def test_final_stalled_stop_does_not_overwrite_evidence_recorded_during_cancel(self):
        from . import reconciliation
        saved, select = self.stalled_stop_store(attempts=2)
        observed = {"purpose": "article", "state": "observed", "head_sha": "d" * 40}

        def stop(*args, **kwargs):
            saved["result"]["publication_evidence_v1"] = observed
            return SimpleNamespace(status_code=202, json=lambda: {})

        with patch.object(reconciliation.ContentFactoryRun.objects, "filter", side_effect=select), \
                patch.object(reconciliation.requests, "post", side_effect=stop):
            outcome = reconciliation._stop_stalled_article(self.run,
                base_url="https://worker.fixture.test", headers={}, now=timezone.now())
        self.assertEqual(saved["result"]["publication_evidence_v1"], observed)
        self.assertEqual(saved["status"], "running")
        self.assertEqual(saved["result"]["article_stop_attempts"], 3)
        self.assertEqual(saved["updated_at"], self.run.updated_at)
        self.assertEqual(outcome, "callback_won")

    def test_later_unknown_receipt_quarantines_pending_credit_without_losing_obligation(self):
        from . import reconciliation
        self.cancel()
        later = self.reseal({**self.receipt, "state_version": 10, "outcome": "unknown", "delivered_value": None})
        self.cancel(later)
        with patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch("organizations.models.Organization.objects.select_for_update"), \
                patch.object(reconciliation.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.billing_lineage.original_article_spend_for_run") as resolve, \
                patch("integrations.services.article_generation.refund_content_factory_request_for_user") as credit:
            locked.return_value.filter.return_value.first.return_value = self.run
            reconciliation._refund_failed_run(self.run, reason="test")
        resolve.assert_not_called()
        credit.assert_not_called()
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "needs_reconciliation")
        self.assertTrue(self.run.result["article_terminal_refund"]["paid_obligation"])
        self.assertTrue(self.run.result["reconciliation_refund_pending"])

    def test_unresolved_original_spend_remains_pending(self):
        from . import reconciliation
        self.cancel()
        with patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch("organizations.models.Organization.objects.select_for_update"), \
                patch.object(reconciliation.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.billing_lineage.original_article_spend_for_run", return_value=None), \
                self.assertRaises(ValueError):
            locked.return_value.filter.return_value.first.return_value = self.run
            reconciliation._refund_failed_run(self.run, reason="test")
        self.assertTrue(self.run.result["reconciliation_refund_pending"])
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "pending")

    def test_exact_resumed_cf_receipt_requires_current_attempt_and_original_payment(self):
        import json
        from pathlib import Path
        from .article_publication_evidence import cancellation_result
        fixture = json.loads((Path(__file__).parent / "test_fixtures/article-cancellation-resumed-no-value-v1.json").read_text())
        self.run.run_id = fixture["resumed_request"]["run_id"]
        self.run.result = {"generation": 0, "state_version": 1}
        self.run.run_request = {**fixture["initial_request"], "roo_points_cost": 6}
        with self.assertRaises(ValueError):
            cancellation_result(self.run, fixture["cancellation_response"])
        self.run.run_request = {**fixture["resumed_request"], "roo_points_cost": 6}
        result = cancellation_result(self.run, fixture["cancellation_response"])
        self.assertTrue(result["reconciliation_refund_pending"])
        self.assertEqual(result["article_terminal_refund"]["cancellation_receipt_id"],
            "e34dcdddf09fdcdb5e25f13831747842822cb5adcc9e3f6cfea95dc37f04e0d3")

    def test_the_message_that_an_article_failed_gives_nothing_back_by_itself(self):
        """Its points go back once it is certain that no article comes (founder_articles.unwritten)."""
        from integrations.services import article_generation
        self.run.status = "failed"
        for action in ({}, {"roo_points_action": "article_generation"}):
            job = SimpleNamespace(job_id=self.run.run_id, domain=self.run.domain, request_meta=action,
                billing_status="charged", client_request_id="original-charge", billing_ledger_id=123, status="failed")
            with self.subTest(action=action), patch.object(article_generation, "_refund_content_factory_request") as credit, \
                    patch("content_factory.reconciliation._refund_failed_run") as settle:
                self.assertEqual(article_generation.maybe_auto_refund_terminal_failure(job,
                    error_code="RUN_BUDGET_EXHAUSTED", error_message="Failed"), (False, 0))
            credit.assert_not_called()
            settle.assert_not_called()

    def test_without_proof_the_stop_is_owed_before_any_ledger_is_read(self):
        from . import reconciliation
        self.run.status = "failed"
        self.run.result = {"error_code": "PUBLISH_FAILED"}
        with patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch("organizations.models.Organization.objects.select_for_update"), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.billing_lineage.original_article_spend_for_run") as resolve:
            locked.return_value.filter.return_value.first.return_value = self.run
            reconciliation._refund_failed_run(self.run, reason="Lost response")
        resolve.assert_not_called()
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "stop_required")
        self.assertTrue(self.run.result["reconciliation_refund_pending"])

    def test_the_proof_gives_the_original_payment_back_once(self):
        from . import reconciliation
        self.stopped_without_proof()
        self.sweep({"article_cancellation_v1": self.receipt})
        spend = SimpleNamespace(user=SimpleNamespace(pk=5), idempotency_key="content_factory:charge:original-charge",
            created_by_slack_id="U-payer")
        with patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch("organizations.models.Organization.objects.select_for_update"), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.billing_lineage.original_article_spend_for_run", return_value=spend), \
                patch("integrations.services.article_generation.refund_content_factory_request_for_user",
                    return_value=SimpleNamespace(pk=222)) as credit:
            locked.return_value.filter.return_value.first.return_value = self.run
            for _ in range(2):
                reconciliation._refund_failed_run(self.run, reason="Stopped before delivery")
        credit.assert_called_once()
        self.assertEqual(credit.call_args.kwargs["article_request"]["client_request_id"], "original-charge")
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "refunded")
        self.assertEqual(self.run.result["article_terminal_refund"]["refund_ledger_id"], "222")
        self.assertFalse(self.run.result["reconciliation_refund_pending"])

    def test_a_later_snapshot_cannot_replace_what_a_publisher_left_behind(self):
        import json
        from pathlib import Path
        from .service_views import _merge_django_owned_run_result
        fixture = json.loads((Path(__file__).parent / "test_fixtures/article-publication-failed-pending-v1.json").read_text())
        original = fixture["failed_snapshot"]["result"]
        for snapshot in (original, {"error_code": "PUBLISH_FAILED"},
                {"publication_evidence_v1": {**original["publication_evidence_v1"], "purpose": "setup", "state": "observed"}}):
            with self.subTest(snapshot=sorted(snapshot)):
                self.assertEqual(_merge_django_owned_run_result(original, snapshot)["publication_evidence_v1"],
                    original["publication_evidence_v1"])

    def test_a_partial_snapshot_keeps_the_exact_scope_and_the_delivery_somebody_agreed_to(self):
        from .service_views import _merge_django_owned_run_request
        from .editorial_run_state import EditorialRunConflict
        original = {**self.run.run_request,
            "delivery_mode": "publish_code", "requested_delivery_mode": "publish_code", "delivery_mode_confirmed": True}
        merged = _merge_django_owned_run_request(original, {"keyword": "updated", "app_root": "", "branch": "main"})
        for key, value in original.items():
            self.assertEqual(merged[key], value)
        self.assertNotIn("app_root", merged)
        self.assertNotIn("branch", merged)
        for field, value in (("expected_source_sha", "b" * 40), ("github_repo", "fixture/other"),
                ("operation_attempt", 3), ("deletion_epoch", False),
                ("delivery_mode", "content_only"), ("requested_delivery_mode", "content_only"), ("delivery_mode_confirmed", 1)):
            with self.subTest(field=field), self.assertRaises(EditorialRunConflict):
                _merge_django_owned_run_request(original, {field: value})

    def test_credit_recheck_does_not_restart_exhausted_stop_attempts(self):
        from . import reconciliation
        self.run.status = "failed"
        self.run.result = {"article_settlement_attempts": 3,
            "article_terminal_refund": {"status": "needs_reconciliation", "paid_obligation": True},
            "reconciliation_refund_pending": True}
        with patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch("organizations.models.Organization.objects.select_for_update"), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.billing_lineage.original_article_spend_for_run") as resolve:
            locked.return_value.filter.return_value.first.return_value = self.run
            reconciliation._refund_failed_run(self.run, reason="repeated callback")
        resolve.assert_not_called()
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "needs_reconciliation")
        self.assertEqual(self.run.result["article_settlement_attempts"], 3)

    def test_the_refund_sweep_tries_an_owed_credit_again(self):
        from . import reconciliation
        self.run.result.update(article_terminal_refund={"status": "pending", "paid_obligation": True},
            reconciliation_refund_pending=True)
        rows = Mock()
        rows.filter.return_value = rows
        rows.__getitem__ = Mock(return_value=[self.run])
        with patch.object(reconciliation.ContentFactoryRun.objects, "filter", return_value=rows) as select, \
                patch.object(reconciliation, "_refund_failed_run") as settle:
            reconciliation._settle_sweep_refunds(limit=10)
        self.assertEqual(select.call_args.kwargs["status__in"], ["cancelled", "denied", "failed"])
        settle.assert_called_once_with(self.run, reason="run_reconciliation_failed")

    def test_a_look_at_the_writer_cannot_erase_or_invent_refund_work(self):
        owned = {"article_terminal_refund": {"status": "pending", "paid_obligation": True},
            "reconciliation_refund_pending": True, "dispatch_rejection_v1": {"version": 1}}
        remote = {"status": "failed", "error_code": "dispatch_rejected"}
        merged = views._merge_django_owned_article_result({**self.run.result, **owned}, remote)
        self.assertEqual({key: merged.get(key) for key in owned}, owned)
        invented = views._merge_django_owned_article_result(self.run.result, {**remote,
            "article_terminal_refund": {"status": "refunded"}, "dispatch_rejection_v1": {"version": 1}})
        self.assertNotIn("article_terminal_refund", invented)
        self.assertNotIn("dispatch_rejection_v1", invented)

    def test_whether_anything_of_an_article_was_saved(self):
        from .article_publication_evidence import delivered_content
        for expected, result, acceptance in ((False, {"failure": {"code": "EDITORIAL_REJECTED"}}, {}),
                (True, {"content_package": {"content_packaged": True}}, {}), (True, {"markdown": "Saved reviewable draft"}, {}),
                (True, {}, {"content_packaged": True})):
            with self.subTest(result=result, acceptance=acceptance):
                self.assertIs(delivered_content(SimpleNamespace(result=result, acceptance_summary=acceptance)), expected)


class DraftStopReceiptTests(SimpleTestCase):
    """PawShare run 9f479633 (29 Oct 2026): a draft's stop receipt could not bind its scope, so its points stayed away.

    The backend saves a draft without connection keys; the writer's receipt names each of them as null.
    """

    KEY = "vibe-article-job:9f479633"

    def setUp(self):
        self.run = SimpleNamespace(pk=41, run_id="9f479633-pawshare", organization_id=124, domain="pawshare.test",
            workflow="article_generation", github_repo="", status="failed", current_step="plan_article",
            approval_state="not_required", resume_available=False, acceptance_summary={}, verification_summary={},
            error="The saved operation requires the recorded recovery action.", save=Mock(), run_request={
                "client_request_id": self.KEY, "domain": "pawshare.test", "github_repo": "",
                "delivery_mode": "content_only", "delivery_mode_confirmed": True,
                "roo_points_cost": 12, "roo_points_ledger_id": "5481", "roo_points_billing_status": "charged"},
            result={"status": "failed", "generation": 0, "state_version": 4, "error_code": "CORPUS_INCOMPLETE",
                "requires_user_action": True, "retryable": False, "retry_available": False, "recovery": {},
                "recovery_intents": {}, "failure": {"version": 1, "code": "CORPUS_INCOMPLETE", "step": "plan_article",
                    "retryable": False, "requires_user_action": True, "retry_policy": "explicit_action",
                    "next_action": "restore_complete_production_corpus"}})

    def worker_receipt(self, **changes):
        """Content Factory's stop receipt: its request model records each unset scope key as null."""
        from hashlib import sha256
        from .website_failure_contract import canonical_bytes
        scope = {"website_connection_id": None, "connection_generation": None, "connection_target_id": None,
            "repository_id": None, "github_repo": None, "expected_source_sha": None, "operation_id": None,
            "operation_attempt": None, "deletion_epoch": None, "client_request_id": self.KEY}
        receipt = {"version": 1, "purpose": "article_cancellation", "run_id": self.run.run_id, "goal_id": None,
            "scope": {**scope, **changes.pop("scope", {})}, "generation": 0, "state_version": 5,
            "outcome": "no_article_effect", "cancelled": True, "delivered_value": False,
            "watermark": {"operation_id": None, "attempt": None, "cancelled": True}, **changes}
        receipt["receipt_id"] = sha256(canonical_bytes(receipt)).hexdigest()
        return receipt

    def credit(self):
        from . import reconciliation
        spend = SimpleNamespace(user=SimpleNamespace(pk=5), idempotency_key=f"content_factory:charge:{self.KEY}",
            created_by_slack_id="U-payer")
        with patch.object(reconciliation.transaction, "atomic", return_value=nullcontext()), \
                patch("organizations.models.Organization.objects.select_for_update"), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update") as locked, \
                patch("content_factory.billing_lineage.original_article_spend_for_run", return_value=spend), \
                patch("integrations.services.article_generation.refund_content_factory_request_for_user",
                    return_value=SimpleNamespace(pk=6101)) as credit:
            locked.return_value.filter.return_value.first.return_value = self.run
            reconciliation._refund_failed_run(self.run, reason="run_reconciliation_failed")
        return credit

    def test_content_only_stop_receipt_binds_unset_scope_but_not_a_different_one(self):
        from .article_publication_evidence import cancellation_receipt
        self.assertEqual(cancellation_receipt(self.run, {"article_cancellation_v1": self.worker_receipt()})["outcome"],
            "no_article_effect")
        for label, scope in (("repository", {"github_repo": "pawshare/site"}), ("connection", {"website_connection_id": "c-1"}),
                ("explicit_root", {"app_root": ""}), ("other_key", {"client_request_id": "another-charge"})):
            with self.subTest(label), self.assertRaises(ValueError):
                cancellation_receipt(self.run, {"article_cancellation_v1": self.worker_receipt(scope=scope)})

    def test_stop_cannot_credit_a_charge_a_restart_already_reused(self):
        from .article_publication_evidence import cancellation_result, refund_reconciliation_reason
        self.run.result["article_terminal_refund"] = {"status": "stop_required", "paid_obligation": True}
        self.run.result.update(restart_receipt={"state": "completed"}, restart_child_run_id="replacement")
        self.run.result = cancellation_result(self.run, {"article_cancellation_v1": self.worker_receipt()})
        self.run.status = "cancelled"
        self.assertEqual(refund_reconciliation_reason(self.run), "needs_reconciliation")
        credit = self.credit()
        credit.assert_not_called()
        self.assertEqual(self.run.result["article_terminal_refund"]["status"], "needs_reconciliation")
        self.assertTrue(self.run.result["reconciliation_refund_pending"])
