"""Compact Pulse sync serialization without database access."""
from datetime import date, datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from django.test import SimpleTestCase
from rest_framework.exceptions import ParseError, ValidationError
from startup_updates.revisions import saved_revision_reference
from startup_updates.worker_progress import MAX_PROGRESS_BYTES, _progress_payload
from . import service_views as views


ACK_KEYS = {"run_id", "workflow", "domain", "status", "current_step", "step_order",
    "run_request", "error", "resume_available", "created_at", "updated_at"}


class PulseSyncAckTests(SimpleTestCase):
    def test_ack_has_only_control_fields_and_never_traverses_steps(self):
        now = datetime(2026, 10, 18, tzinfo=timezone.utc)
        run = SimpleNamespace(run_id="ack", workflow="startup_monthly_update", domain="example.invalid",
            status="running", current_step="gmail_backfill", step_order=["gmail_backfill"],
            run_request={"frozen": True}, error="", resume_available=False, created_at=now, updated_at=now,
            result={"private": "large source"}, steps=Mock())
        reply = views._serialize_content_factory_run_ack(run)
        self.assertEqual(set(reply), ACK_KEYS)
        self.assertEqual(reply["run_request"], {"frozen": True})
        self.assertIsNone(reply["error"])
        self.assertEqual(reply["updated_at"], now.isoformat())
        self.assertFalse(run.steps.mock_calls)

    def test_put_threads_ack_header_to_snapshot_receiver(self):
        # Exercise the real legacy method underneath its authority decorator;
        # endpoint authorization/cancellation is covered by the DB and guard suites.
        method = views.ContentFactoryRunView._put_legacy.__wrapped__
        for headers, expected in (({"X-Run-Sync-Response": "ack"}, True), ({}, False)):
            with self.subTest(headers=headers), patch.object(views, "_apply_run_snapshot") as apply:
                request = SimpleNamespace(data={"workflow": "startup_monthly_update"}, headers=headers)
                method(views.ContentFactoryRunView(), request, run_id="ack")
                apply.assert_called_once_with(
                    "ack", {**request.data, "pulse_execution_token": None}, ack=expected
                )

    def test_execution_fence_comes_only_from_the_trusted_header(self):
        method = views.ContentFactoryRunView._put_legacy.__wrapped__
        for token in (None, "current-worker-epoch"):
            with self.subTest(token=token), patch.object(views, "_apply_run_snapshot") as apply:
                headers = {"X-Pulse-Execution-Token": token} if token else {}
                request = SimpleNamespace(
                    data={"workflow": "startup_monthly_update", "pulse_execution_token": "forged-body-token"},
                    headers=headers,
                )
                method(views.ContentFactoryRunView(), request, run_id="fenced")
                apply.assert_called_once_with(
                    "fenced", {"workflow": "startup_monthly_update", "pulse_execution_token": token}, ack=False
                )
                self.assertEqual(request.data["pulse_execution_token"], "forged-body-token")


class PulseSmallCheckpointTests(SimpleTestCase):
    def request(self, body):
        return SimpleNamespace(content_type="application/json", stream=BytesIO(body))

    def test_rejects_oversized_progress_before_parsing_and_rejects_extra_fields(self):
        stream = self.request(b"x" * (2 * MAX_PROGRESS_BYTES))
        with self.assertRaises(ParseError):
            _progress_payload(stream)
        self.assertEqual(stream.stream.tell(), MAX_PROGRESS_BYTES + 1)
        for body in (
            b'{"transition":"checkpoint_rejected","result":{"source":"private"}}',
            b'{"transition":"draft_saved","revision_ids":[true]}',
            b'{"transition":"draft_saved","revision_ids":[224,224]}',
        ):
            with self.subTest(body=body), self.assertRaises(ValidationError):
                _progress_payload(self.request(body))
        self.assertEqual(
            _progress_payload(self.request(b'{"transition":"draft_saved","revision_ids":[224]}')),
            {"transition": "draft_saved", "revision_ids": [224]},
        )

    def test_saved_reference_does_not_read_snapshot_evidence(self):
        # Omit the snapshot payload on purpose. Reading it would defeat recovery.
        snapshot = SimpleNamespace(organization_id=16, month=date(2026, 11, 1), content_hash="snapshot-hash")
        revision = SimpleNamespace(
            snapshot=snapshot, snapshot_id=58, draft_id=141, pk=224,
            number=3, content_hash="revision-hash", audience="community",
        )
        self.assertEqual(saved_revision_reference(revision), {
            "receiptVersion": 3, "organizationId": 16, "updateId": 141, "month": "2026-11-01",
            "revisionId": 224, "revision": 3, "revisionHash": "revision-hash", "snapshotId": 58,
            "snapshotHash": "snapshot-hash", "audience": "community",
        })
