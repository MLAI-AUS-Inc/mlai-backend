"""A Pulse status poll may read run metadata, even when its evidence is large."""
from datetime import date, timedelta

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase

from organizations.models import Organization
from startup_updates import services
from startup_updates.execution import PULSE_CHECKPOINT_SIZE_ERROR
from vibe_raising.pulse_run_reads import read_run_status
from vibe_raising.views import _serialize_run_summary, _serialize_run_progress, _top_level_source_warnings
from workflow_runs.models import ContentFactoryRun


class PulseRunReadTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(domain="pulse-read.example", name="Pulse read")

    def create(self, run_id, request, result, status="completed"):
        return ContentFactoryRun.objects.create(
            organization=self.org, workflow=services.STARTUP_UPDATE_WORKFLOW, domain=self.org.domain,
            run_id=run_id, status=status, run_request=request, result=result,
            current_step="extract", step_order=["extract"],
        )

    def test_progress_preserves_worker_state_without_loading_source_or_checkpoint(self):
        oversized = "private evidence " * 100000
        run = self.create("large", {
            "manual_summary": oversized, "input_sources": ["slack"], "target_month": "2026-11-01",
            "external_context": {"slack": {"warnings": ["partial"], "threads": [oversized]}},
        }, {
            "worker_checkpoint": oversized, "_valley_meta": {"last_heartbeat_at": "2026-11-30T12:00:00Z"},
            "source_preflight": {"checks": [{"provider": "slack", "status": "ready"}]},
            "event_source_progress": {"bank_feed": {"skipped_rows": 3}},
            "failure": {"code": PULSE_CHECKPOINT_SIZE_ERROR},
        }, status="blocked")
        run.steps.create(step_key="extract", status="running", artifacts=[{"type": "receipt"}])
        with self.assertNumQueries(1):
            projected = read_run_status(ContentFactoryRun.objects.filter(pk=run.pk))
        self.assertNotIn("worker_checkpoint", projected.result)
        self.assertNotIn("manual_summary", projected.run_request)
        self.assertEqual(projected.run_request["external_context"], {"slack": {"warnings": ["partial"]}})
        with self.assertNumQueries(1):
            summary = _serialize_run_summary(projected)
            progress = _serialize_run_progress(projected, step_states=summary["stepStates"])
            warnings = _top_level_source_warnings(projected)
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary, _serialize_run_summary(run))
        self.assertEqual(progress, _serialize_run_progress(run, step_states=summary["stepStates"]))
        self.assertEqual(warnings, _top_level_source_warnings(run))

    def test_month_list_projects_held_queue_state_and_does_not_redispatch(self):
        from django.utils import timezone
        from community_chat.startups.runs import _light_runs, run_summary
        from startup_updates.run_queue import hold_payload, self_heal
        from unittest.mock import Mock

        self.create("active", {"target_month": "2026-11-01"}, {}, "running")
        self.create("held", {
            "target_month": "2026-10-01",
            "pulse_queue": hold_payload("active"),
            "manual_summary": "private text " * 10000,
        }, {}, "queued")
        projected, _ = _light_runs(self.org, timezone.now() - timedelta(days=1))
        self.assertNotIn("manual_summary", projected.run_request)
        summary = run_summary(projected, None)
        self.assertEqual(summary["phase"], "queued")
        self.assertEqual(summary["queuePosition"], 1)
        self.assertEqual(summary["targetMonth"], "2026-10-01")
        load_run = Mock()
        self.assertFalse(self_heal(projected, load_run=load_run))
        load_run.assert_not_called()
        self.assertIsNone(services.get_open_startup_update_run(organization=self.org, target_month=date(2026, 10, 1)))

    def test_history_prefers_exact_pin_then_legacy_and_preserves_month_and_review(self):
        base = {"target_month": "2026-11-01", "input_sources": ["gmail"]}
        exact = self.create("exact", {**base, "google_connection_id": "23"}, {}, "running")
        self.create("foreign", {**base, "google_connection_id": 45}, {}, "running")
        legacy = self.create("legacy", {"draft_months": ["2026-11-01"]}, {}, "running")
        review = self.create("review", base, {"review_required": True}, "blocked")
        self.assertEqual(services.get_latest_startup_update_run(organization=self.org, google_connection_id=23).pk, exact.pk)
        chosen = services.get_open_startup_update_run(
            organization=self.org, google_connection_id=23, input_sources=["gmail"], target_month=date(2026, 11, 1))
        self.assertEqual(chosen.pk, exact.pk)
        self.assertIn("result", chosen.get_deferred_fields())
        self.assertIn("run_request", chosen.get_deferred_fields())
        review.refresh_from_db()
        self.assertEqual(review.status, "completed")
        self.assertEqual(services.get_open_startup_update_run(organization=self.org, google_connection_id=99).pk, legacy.pk)
        self.assertEqual(services.get_latest_startup_update_run(organization=self.org, google_connection_id=99).pk, review.pk)



@skipUnless(connection.vendor == "postgresql", "Concurrent promotion requires PostgreSQL row locks")
class PulseRunPromotionTests(TransactionTestCase):
    def test_concurrent_promoters_release_only_the_oldest_held_month(self):
        from startup_updates.run_queue import HOLD_KEY, hold_payload, promote_next_held_run

        organization = Organization.objects.create(domain="pulse-queue.example", name="Pulse queue")
        held = [
            ContentFactoryRun.objects.create(
                organization=organization, workflow=services.STARTUP_UPDATE_WORKFLOW, domain=organization.domain,
                run_id=name, status="queued", run_request={HOLD_KEY: hold_payload("previous")},
            )
            for name in ("earlier-month", "later-month")
        ]
        start = Barrier(2)

        def promote():
            close_old_connections()
            try:
                start.wait(5)
                result = promote_next_held_run(organization)
                return result.pk if result else None
            finally:
                connection.close()

        with patch("startup_updates.run_queue._dispatch") as dispatch, ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: promote(), held))
        self.assertCountEqual(outcomes, [held[0].pk, None])
        dispatch.assert_called_once_with(held[0])
        held[0].refresh_from_db()
        held[1].refresh_from_db()
        self.assertNotIn(HOLD_KEY, held[0].run_request)
        self.assertIn(HOLD_KEY, held[1].run_request)
