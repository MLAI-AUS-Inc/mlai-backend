from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from content_factory.run_read_projection import PULSE_WORKER_VIEW, load_pulse_worker_run
from content_factory.service_views import ContentFactoryRunView


class PulseWorkerProjectionTests(SimpleTestCase):
    def setUp(self):
        self.result = {
            "source_evidence": {"gmail": "x" * 10000},
            "update_candidates": [{"id": 99}],
            "_cancel_backups": {"draft": {"id": 4}},
            "startup_memory": {"history": [1, 2]},
            "_valley_meta": {"lease_owner": "synthetic", "dead_letters": [{"step_key": "draft_generation"}]},
            "_pulse_execution": {"token": 17},
            "failure": {"code": "PULSE_CHECKPOINT_TOO_LARGE"},
            "pending_drafts": [{"snapshot_id": 33, "month": "2026-11-01"}],
            "saved_revision_refs": [{"revisionId": 7, "snapshotId": 33}],
            "completed_review_shards": {"key": {"findings": ["example"]}},
            "preflight_retry_at": "2026-12-02T12:15:00Z",
            "unrecognized_legacy_key": {"source_evidence": "retain nested data"},
        }
        self.run = SimpleNamespace(
            workflow="startup_monthly_update",
            result=self.result,
            run_request={"startup_memory": {"history": [9]}, "saved_revisions": {"2026-11-01": {"revision_id": 7}}},
        )

    def test_compact_pulse_retains_complete_recovery_and_authoritative_request(self):
        run_request = self.run.run_request
        rows = Mock(db="default")
        rows.first.return_value = self.run
        with patch("content_factory.run_read_projection.connections", {"default": SimpleNamespace(vendor="sqlite")}):
            projected = load_pulse_worker_run(rows)
        self.assertEqual(projected.result, {
            key: value for key, value in self.result.items()
            if key not in {"source_evidence", "update_candidates", "_cancel_backups", "startup_memory"}
        })
        self.assertIn("source_evidence", self.result)
        self.assertIs(projected.run_request, run_request)

    def test_other_workflows_and_legacy_non_objects_are_passed_through(self):
        rows = Mock(db="default")
        rows.first.return_value = self.run
        with patch("content_factory.run_read_projection.connections", {"default": SimpleNamespace(vendor="sqlite")}):
            self.run.workflow = "article_system_setup"
            self.assertIs(load_pulse_worker_run(rows).result, self.result)
            self.run.workflow = "startup_monthly_update"
            self.run.result = ["legacy"]
            self.assertEqual(load_pulse_worker_run(rows).result, ["legacy"])

    def test_only_exact_worker_opt_in_uses_projection(self):
        for param in (None, "unknown", PULSE_WORKER_VIEW):
            with (
                self.subTest(param=param),
                patch("content_factory.service_views.ContentFactoryRun.objects") as manager,
                patch("content_factory.run_read_projection.load_pulse_worker_run") as projected,
                patch("content_factory.service_views._serialize_content_factory_run", return_value={"run_id": "run"}),
            ):
                manager.filter.return_value.first.return_value = self.run
                projected.return_value = self.run
                request = SimpleNamespace(query_params={"view": param})
                response = ContentFactoryRunView().get(request, "run")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, {"run_id": "run"})
                if param == PULSE_WORKER_VIEW:
                    projected.assert_called_once_with(manager.filter.return_value)
                    manager.filter.return_value.first.assert_not_called()
                    self.assertEqual(response.headers["Cache-Control"], "private, no-store")
                else:
                    projected.assert_not_called()
                    manager.filter.return_value.first.assert_called_once_with()

    def test_missing_run_remains_404_for_opt_in(self):
        with (
            patch("content_factory.service_views.ContentFactoryRun.objects"),
            patch("content_factory.run_read_projection.load_pulse_worker_run", return_value=None),
        ):
            request = SimpleNamespace(query_params={"view": PULSE_WORKER_VIEW})
            self.assertEqual(ContentFactoryRunView().get(request, "missing").status_code, 404)
