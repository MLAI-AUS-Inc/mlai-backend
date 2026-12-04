"""Capture queue behavior with independent workers and committed PostgreSQL rows."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event
from unittest.mock import patch

from django.core.management import call_command
from django.db import close_old_connections, connection, connections
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from startup_updates import snapshot_queue, tests_work_units
from startup_updates.models import (
    MonthlyEvidenceFragment,
    MonthlyEvidenceSnapshot,
    MonthlyUpdateDraft,
)
from startup_updates.revisions import capture_snapshot
from workflow_runs.models import ContentFactoryRun


@override_settings(MLAI_API_KEY="test-work-units")
class SnapshotQueueTests(TransactionTestCase):
    create_run = tests_work_units.PulseWorkUnitTests.create_run
    url_for = tests_work_units.PulseWorkUnitTests.url_for

    def setUp(self):
        tests_work_units.PulseWorkUnitTests.setUp(self)
        self.month = date(2026, 3, 1)
        self.run.run_request.update(
            target_month=str(self.month),
            draft_months=[str(self.month)],
            reporting_timezone="UTC",
            source_period_contract="calendar_month_v1",
            source_receipt_storage_version=2,
            narrative_period={
                "start": "2026-03-01T00:00:00+00:00",
                "end": "2026-04-01T00:00:00+00:00",
                "timezone": "UTC",
                "end_exclusive": True,
            },
        )
        self.run.save(update_fields=["run_request"])
        self.url = reverse("startup_updates_evidence_snapshot", args=[self.run.run_id])
        self.headers = {
            "HTTP_X_PULSE_CAPTURE_MODE": "queued-v1",
            "HTTP_X_PULSE_SNAPSHOT_VIEW": "generation-v2",
        }

    def poll(self):
        return self.api.post(self.url, {}, format="json", **self.headers)

    def test_async_capture_is_idempotent_through_command_and_fenced_poll(self):
        for _ in range(2):
            response = self.poll()
            self.assertEqual(
                (response.status_code, response.data), (202, {"snapshotPending": True})
            )
        self.assertEqual(snapshot_queue._jobs().count(), 1)
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        call_command("run_pulse_snapshot_worker", once=True)
        first = self.poll()
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(self.poll().data, first.data)
        self.assertEqual(MonthlyEvidenceSnapshot.objects.count(), 1)
        self.assertFalse(snapshot_queue._jobs().exists())
        self.api.credentials(
            HTTP_X_API_KEY="test-work-units", HTTP_X_PULSE_EXECUTION_TOKEN="stale"
        )
        self.assertEqual(self.poll().status_code, 409)

    def test_crash_rolls_back_and_releases_job_for_another_process(self):
        self.poll()

        class WorkerCrash(BaseException):
            pass

        def crash_after_write(*args, **kwargs):
            capture_snapshot(*args, **kwargs)
            raise WorkerCrash

        with (
            patch(
                "startup_updates.revisions.capture_snapshot",
                side_effect=crash_after_write,
            ),
            self.assertRaises(WorkerCrash),
        ):
            snapshot_queue.run_once()
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        self.assertFalse(MonthlyEvidenceFragment.objects.exists())
        self.assertTrue(snapshot_queue.run_once())
        self.assertEqual(self.poll().status_code, 200)

    def while_capturing(self, action):
        if connection.vendor != "postgresql":
            self.skipTest("Independent claims require PostgreSQL advisory locks.")
        self.assertEqual(self.poll().status_code, 202)
        written, release = Event(), Event()

        def hold_after_write(*args, **kwargs):
            result = capture_snapshot(*args, **kwargs)
            written.set()
            if not release.wait(8):
                raise AssertionError(
                    "The polling or mutation request waited for capture."
                )
            return result

        def worker():
            close_old_connections()
            try:
                return snapshot_queue.run_once()
            finally:
                connections.close_all()

        with (
            patch(
                "startup_updates.revisions.capture_snapshot",
                side_effect=hold_after_write,
            ),
            ThreadPoolExecutor(1) as pool,
        ):
            job = pool.submit(worker)
            try:
                self.assertTrue(written.wait(8))
                action()
            finally:
                release.set()
            self.assertTrue(job.result(timeout=8))

    def test_another_lease_and_another_worker_during_capture(self):
        def reclaim():
            self.assertFalse(snapshot_queue.run_once())
            claim = self.api.post(
                reverse("startup_updates_execution", args=[self.run.run_id]),
                {"owner": "replacement"},
                format="json",
            )
            self.assertEqual(claim.data["snapshot_queue_protocol"], 1)
            self.api.credentials(
                HTTP_X_API_KEY="test-work-units",
                HTTP_X_PULSE_EXECUTION_TOKEN=str(claim.data["token"]),
            )
            self.assertEqual(self.poll().status_code, 202)

        self.while_capturing(reclaim)
        self.assertEqual(self.poll().status_code, 200)
        self.assertEqual(MonthlyEvidenceSnapshot.objects.count(), 1)

    def test_retained_owner_during_capture_rolls_back_worker_evidence(self):
        from content_factory.run_ownership import OWNER_RESULT_KEY

        def switch_owner():
            self.run.refresh_from_db()
            self.run.result[OWNER_RESULT_KEY] = {"generation": 1}
            self.run.save(update_fields=["result", "updated_at"])

        self.while_capturing(switch_owner)
        self.run.refresh_from_db()
        self.assertIn(OWNER_RESULT_KEY, self.run.result)
        self.assertNotIn("evidence_snapshots", self.run.run_request)
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        self.assertFalse(MonthlyEvidenceFragment.objects.exists())

    def test_cancelled_run_rolls_back_speculative_snapshot(self):
        self.while_capturing(
            lambda: ContentFactoryRun.objects.filter(pk=self.run.pk).update(
                status="cancelled"
            )
        )
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        self.assertFalse(MonthlyEvidenceFragment.objects.exists())
        self.run.refresh_from_db()
        self.assertNotIn("evidence_snapshots", self.run.run_request)

    def test_replaced_input_rolls_back_then_can_recapture(self):
        def change():
            ContentFactoryRun.objects.filter(pk=self.run.pk).update(
                run_request={**self.run.run_request, "manual_summary": "changed"}
            )

        self.while_capturing(change)
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        snapshot_queue._jobs().update(created_at=timezone.now() - timedelta(seconds=1))
        self.assertTrue(snapshot_queue.run_once())
        self.assertEqual(self.poll().status_code, 200)

    def test_source_row_changes_during_capture_discard_current_generation(self):
        def invalidate():
            # Receipt staging/completion calls this under its run authority lock.
            snapshot_queue.source_changed(self.run.pk)

        self.while_capturing(invalidate)
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        self.assertTrue(snapshot_queue.run_once())
        self.assertEqual(self.poll().status_code, 200)

    def test_foreign_or_changed_base_is_a_permanent_failure_with_no_partial_pin(self):
        wrong = MonthlyUpdateDraft.objects.create(
            organization=self.org, month=self.month
        )
        self.run.run_request.update(update_id=wrong.pk, base_revision=999999)
        self.run.save(update_fields=["run_request"])
        self.assertEqual(self.poll().status_code, 202)
        self.assertTrue(snapshot_queue.run_once())
        self.assertFalse(snapshot_queue.run_once())
        failed = self.poll()
        self.assertEqual(failed.status_code, 409, failed.data)
        self.assertEqual(failed.data["code"], "PULSE_SNAPSHOT_CAPTURE_FAILED")
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())

    def test_disconnected_source_during_capture_cannot_pin_evidence(self):
        from integrations.models import ExternalServiceConnection

        connector = ExternalServiceConnection.objects.create(
            user=self.binding.user,
            organization=self.org,
            provider="linear",
            access_token="fixture-only",
        )
        self.run.run_request.update(
            input_sources=["linear"], source_connection_pins={"linear": connector.pk}
        )
        self.run.save(update_fields=["run_request"])

        def disconnect():
            ExternalServiceConnection.objects.filter(pk=connector.pk).update(
                status="disconnected"
            )

        self.while_capturing(disconnect)
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        self.assertEqual(
            snapshot_queue._jobs().get().extraction_version, snapshot_queue.FAILED
        )

    def test_retry_backoff_leaves_next_job_available(self):
        from django.db import OperationalError

        self.assertEqual(self.poll().status_code, 202)
        other = self.create_run("other-snapshot")
        other.run_request = self.run.run_request.copy()
        other.save(update_fields=["run_request"])
        other_url = reverse("startup_updates_evidence_snapshot", args=[other.run_id])
        self.assertEqual(
            self.api.post(other_url, {}, format="json", **self.headers).status_code, 202
        )
        with patch(
            "startup_updates.revisions.capture_snapshot",
            side_effect=OperationalError("fixture transient"),
        ):
            self.assertTrue(snapshot_queue.run_once())
        self.assertTrue(snapshot_queue.run_once())
        self.assertEqual(
            self.api.post(other_url, {}, format="json", **self.headers).status_code, 200
        )
        self.assertEqual(self.poll().status_code, 202)
        self.assertTrue(
            snapshot_queue._jobs()
            .filter(run=self.run, created_at__gt=timezone.now())
            .exists()
        )
