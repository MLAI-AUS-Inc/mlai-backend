"""A Pulse status poll may read run metadata, even when its evidence is large."""
from datetime import date

from django.test import TestCase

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
            progress = _serialize_run_progress(projected, summary["stepStates"])
            warnings = _top_level_source_warnings(projected)
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary, _serialize_run_summary(run))
        self.assertEqual(progress, _serialize_run_progress(run, summary["stepStates"]))
        self.assertEqual(warnings, _top_level_source_warnings(run))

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
