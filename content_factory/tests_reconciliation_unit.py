"""Split-run recovery policy with synthetic timestamps and no database."""
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from . import reconciliation


class SplitRunRecoveryTests(SimpleTestCase):
    def test_older_worker_sweep_cannot_claim_recovery_or_exhaust_refund(self):
        run, now = self.fake_run(), timezone.now()
        run.domain, run.workflow = "fixture.test", "article_generation"
        query = Mock()
        query.filter.return_value = query
        query.exclude.return_value = query
        query.order_by.return_value = query
        query.__getitem__ = Mock(return_value=[run])
        with patch.object(reconciliation.ContentFactoryRun.objects, "filter", return_value=query), \
                patch.object(reconciliation, "_settle_stopped_article_runs", return_value=0), \
                patch.object(reconciliation, "_settle_sweep_refunds"), \
                patch.object(reconciliation, "_remote_base_url", return_value="https://fixture.test"), \
                patch.object(reconciliation, "_remote_headers", return_value={}), \
                patch.object(reconciliation, "_stamp_reconciled"), \
                patch.object(reconciliation.requests, "get", return_value=Mock(status_code=200,
                    json=Mock(return_value={"status": "running"}))), \
                patch.object(reconciliation, "worker_recovery_supported", return_value=False), \
                patch.object(reconciliation, "recover_stalled_run") as recover, \
                patch.object(reconciliation, "_finalize_run_failure") as failure:
            self.assertEqual(reconciliation.run_content_factory_reconciliation_sweep(now=now)["remote_active"], 1)
        recover.assert_not_called()
        failure.assert_not_called()

    @contextmanager
    def failure_scope(self, run):
        """The rows that a failure locks, in the order in which it asks for them."""
        from organizations.models import Organization
        events = []
        original = {"organization_id": 7, "run_request": deepcopy(run.run_request)}

        def locked_row(name, row):
            selected = Mock()

            def first():
                events.append(name)
                return row
            selected.filter.return_value.first.side_effect = first
            return selected
        with ExitStack() as stack:
            stack.enter_context(patch.object(reconciliation.transaction, "atomic", side_effect=lambda: nullcontext()))
            read = stack.enter_context(patch.object(reconciliation.ContentFactoryRun.objects, "filter"))
            read.return_value.values.return_value.first.return_value = original
            for model, name, row in ((Organization, "organization", SimpleNamespace(pk=7)),
                    (reconciliation.ContentFactoryRun, "run", run)):
                stack.enter_context(patch.object(model.objects, "select_for_update", return_value=locked_row(name, row)))
            refund = stack.enter_context(patch.object(reconciliation, "_refund_failed_run"))
            yield events, refund

    def finalize(self, run):
        return reconciliation._finalize_run_failure(run.run_id, error="No progress", outcome="worker_recovery_exhausted",
            now=timezone.now())

    def test_a_failure_locks_only_its_startup_then_the_run(self):
        run = self.fake_run()
        with self.failure_scope(run) as (events, refund):
            self.assertTrue(self.finalize(run))
        self.assertEqual(events, ["organization", "run"])
        self.assertEqual((run.status, run.error, run.resume_available), ("failed", "No progress", False))
        self.assertEqual(run.result["reconciliation"]["outcome"], "worker_recovery_exhausted")
        self.assertTrue(run.result["reconciliation_refund_pending"])
        refund.assert_called_once()

    def test_a_failure_loses_to_a_run_that_ended_or_moved_meanwhile(self):
        for changed in ({"status": "completed"}, {"status": "cancelled"}, {"organization_id": 8}):
            with self.subTest(changed=changed):
                run = self.fake_run()
                vars(run).update(changed)
                with self.failure_scope(run) as (_events, refund):
                    self.assertFalse(self.finalize(run))
                run.save.assert_not_called()
                refund.assert_not_called()

    def test_recovery_requires_confirmed_worker_endpoint_version(self):
        for version, allowed in [("2.0.9", False), ("2.1.0", True), (None, False)]:
            with self.subTest(version=version), patch.object(reconciliation.requests, "get",
                    return_value=Mock(status_code=200, json=Mock(return_value={"runtime": {"version": version}}))):
                self.assertIs(reconciliation.worker_recovery_supported(base_url="https://fixture.test", headers={}), allowed)
        with patch.object(reconciliation.requests, "get", side_effect=reconciliation.requests.ConnectionError):
            self.assertFalse(reconciliation.worker_recovery_supported(base_url="https://fixture.test", headers={}))

    def fake_run(self):
        return SimpleNamespace(run_id="fixture-run", workflow="article_generation", result={}, run_request={}, status="running",
            updated_at=timezone.now() - timedelta(minutes=12), organization_id=7, save=Mock())

    def test_fresh_worker_heartbeat_never_recovers(self):
        now = timezone.now()
        self.assertFalse(reconciliation.remote_heartbeat_stale({"activity_heartbeat_at": now.isoformat()}, now=now))
        self.assertTrue(reconciliation.remote_heartbeat_stale({"activity_heartbeat_at": (now - timedelta(minutes=11)).isoformat()}, now=now))

    def test_recovery_acceptance_is_explicit_not_http_success(self):
        self.assertFalse(reconciliation.recovery_was_accepted({"status": "running", "already_queued": True}))
        self.assertTrue(reconciliation.recovery_was_accepted({"recovery_requested": True}))

    def test_recovery_attempt_is_bounded_and_persisted(self):
        run = self.fake_run()
        now = timezone.now()
        with patch.object(reconciliation, "_claim_run_recovery", return_value=True), \
                patch.object(reconciliation, "_record_recovery_result") as record, \
                patch.object(reconciliation.requests, "post", return_value=Mock(status_code=202,
                    json=Mock(return_value={"recovery_requested": True}))) as post:
            self.assertEqual(reconciliation.recover_stalled_run(run, base_url="https://fixture.test", headers={}, now=now), "recovery_requested")
        self.assertTrue(post.call_args.args[0].endswith("/recover"))
        self.assertTrue(record.call_args.kwargs["accepted"])

    def test_refund_completion_merges_latest_result_after_io(self):
        run = self.fake_run()
        run.pk, run.domain = 1, "fixture.test"
        run.result = {"reconciliation_refund_pending": True}
        latest = SimpleNamespace(result={"reconciliation_refund_pending": True, "worker_receipt": "later"},
            run_request={}, save=Mock())
        with patch.object(reconciliation.transaction, "atomic", side_effect=lambda: nullcontext()), \
                patch("organizations.models.Organization.objects.select_for_update"), \
                patch("content_factory.billing_lineage.original_article_spend_for_run", return_value=None), \
                patch.object(reconciliation.ContentFactoryRun.objects, "select_for_update") as runs:
            runs.return_value.filter.return_value.first.return_value = latest
            reconciliation._refund_failed_run(run, reason="test")
        self.assertEqual(latest.result["worker_receipt"], "later")
        self.assertFalse(latest.result["reconciliation_refund_pending"])
