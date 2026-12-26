"""What becomes of a start whose answer got lost, without DB/HTTP."""
from contextlib import ExitStack, nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import dispatch_outbox
from . import vibe_marketing_views as views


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


@override_settings(CONTENT_FACTORY_URL="https://worker.example.test", CONTENT_FACTORY_API_KEY="synthetic", IS_LOCAL_ENV=False)
class DispatchObservationTests(SimpleTestCase):
    @staticmethod
    def response(status, body):
        return SimpleNamespace(status_code=status, content=b"synthetic", json=lambda: body)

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

    def test_received_failure_reason_uses_existing_bounded_secret_redaction(self):
        error = "Queue unavailable\nBearer sensitive-fixture-token token=sensitive-fixture-value " + "x" * 400
        code, message = dispatch_outbox.dispatch_failure_details("received_not_started", {"error": error})
        self.assertEqual(code, "received_not_started")
        self.assertIn("Queue unavailable", message)
        self.assertIn("[redacted]", message)
        self.assertNotIn("sensitive-fixture-token", message)
        self.assertNotIn("sensitive-fixture-value", message)
        self.assertLess(len(message), 450)

    def test_exhausted_outbox_keeps_distinct_no_work_outcomes(self):
        row = SimpleNamespace(client_request_id="saved-key", payload={"request": {}})
        for status, body, code in (
            (404, {"detail": "client_request_id not found"}, "dispatch_never_received"),
            (200, {"key_status": "failed", "error": "worker_queue_unavailable"}, "received_not_started"),
            (200, {"key_status": "failed", "error": "backend_rejected:run_cancelled"}, "dispatch_rejected")):
            with self.subTest(code=code), patch.object(views.http_client, "get", return_value=self.response(status, body)):
                self.assertEqual(dispatch_outbox._resolve_exhausted_dispatch(row), ("failed", code, ""))


class KeyReceiptTests(SimpleTestCase):
    """The writer says by the start's key that it has the run. That is no report of how the run stands."""

    def setUp(self):
        self.run = SimpleNamespace(run_id="article-run", workflow="confirmed_topic", domain="fixture.test",
            github_repo="", slack_user_id="fixture-actor", status="blocked", current_step="blocked",
            error="Waiting for the search service", run_request={"client_request_id": "fixture-key"},
            result={"saved_evidence": {"revision": "current"}}, save=Mock())
        self.receipt = {"run_id": self.run.run_id, "status": "blocked", "client_request_id": "fixture-key",
            "dispatch_recovered_by_key": True}

    def project(self, receipt, *, created=False):
        def get_or_create(**kwargs):
            if created:
                return views.ContentFactoryRun(run_id=kwargs["run_id"], **kwargs["defaults"]), True
            return self.run, False
        with patch.object(views.ContentFactoryRun.objects, "get_or_create", side_effect=get_or_create), \
                patch.object(views, "_persist_web_article_billing_to_job") as bill, \
                patch.object(views, "_merge_job_billing_into_run_request"):
            projected = views._create_local_run(workflow="article_generation", domain="fixture.test",
                remote_data=receipt, payload={"client_request_id": "fixture-key"})
        bill.assert_called_once()
        return projected

    def test_a_late_receipt_keeps_progress_and_every_ending(self):
        for status in ("running", "ready", "completed", "failed", "blocked", "cancelled", "denied"):
            with self.subTest(status=status):
                self.run.status, self.run.current_step, self.run.error = status, "saved-stage", "Saved error"
                projected = self.project(self.receipt)
                self.assertEqual((projected.status, projected.current_step, projected.error),
                                 (status, "saved-stage", "Saved error"))
                self.assertEqual(projected.result, {"saved_evidence": {"revision": "current"}})

    def test_a_receipt_before_any_report_waits_for_the_first_one(self):
        for status in ("blocked", "failed", "completed"):
            with self.subTest(status=status):
                projected = self.project({**self.receipt, "status": status}, created=True)
                self.assertEqual((projected.status, projected.current_step, projected.result), ("queued", "queued", {}))
                self.assertEqual(projected.run_request["client_request_id"], "fixture-key")

    def test_a_whole_answer_still_tells_a_failure(self):
        projected = self.project({"run_id": self.run.run_id, "status": "failed", "current_step": "plan_article",
                                  "error": "Actual failure", "result": {"failure_step": "plan_article"}})
        self.assertEqual((projected.status, projected.error), ("failed", "Actual failure"))
        self.assertEqual(projected.result["failure_step"], "plan_article")
