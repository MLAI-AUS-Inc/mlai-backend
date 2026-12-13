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


class StaffAlertProjectionTests(SimpleTestCase):
    def project(self, workflow, result, **kwargs):
        from content_factory.run_read_projection import iter_staff_alert_runs

        query = Mock(db="default")
        row = dict(pk=1, organization_id=4, run_id="synthetic", workflow=workflow, result=result,
                   run_request={}, status="failed", error="")
        row.update(kwargs)
        query.values.return_value.iterator.return_value = [row]
        with patch("content_factory.run_read_projection.connections", {"default": SimpleNamespace(vendor="sqlite")}):
            run, = iter_staff_alert_runs(query)
        query.values.return_value.iterator.assert_called_once_with(chunk_size=50)
        self.assertFalse(hasattr(run, "save"))
        return run

    def test_staff_scan_omits_pulse_checkpoints_only_and_preserves_rule_inputs(self):
        from django.utils import timezone
        from content_factory import staff_alert_rules as rules
        from content_factory.founder_journey_alerts import is_monthly_owner_cancel, is_scheduler_run, run_alert_id

        checkpoint = {key: {"large": "x" * 10000} for key in (
            "saved_revisions", "evidence_snapshots", "completed_review_shards", "curation", "timeline",
            "founder_review", "completed_curation_batches", "_cancel_backups", "startup_memory",
            "source_evidence", "update_candidates",
        )}
        keep = {"failure": {"kind": "no_facts"}, "_valley_meta": {"cancellation": {"cancelled_by_user_id": 1}},
                "run_owner_v1": {"identity": {"principal": {"kind": "founder"}}},
                "resume_generation": 4, "self_heal_v1": {"ladder_exhausted": True},
                "unknown": {"timeline": ["must stay"]}}
        original = {**keep, **checkpoint}
        run = self.project("startup_monthly_update", original)
        full = SimpleNamespace(**{**vars(run), "result": original})
        self.assertEqual(run.result, keep)
        self.assertIn("timeline", original)
        now = timezone.now()
        self.assertEqual(rules._run_reasons(run, now), rules._run_reasons(full, now))
        self.assertEqual(run_alert_id(run, "our_team_item"), run_alert_id(full, "our_team_item"))
        self.assertEqual(is_scheduler_run(run), is_scheduler_run(full))
        self.assertTrue(is_monthly_owner_cancel(self.project(
            "startup_monthly_update", {**original, "cancellation_reason": "owner_cancelled"}, status="cancelled")))
        self.assertIs(self.project("direct_generate", original).result, original)
        self.assertEqual(self.project("startup_monthly_update", ["legacy"]).result, ["legacy"])

    def test_postgres_scan_selects_only_the_trimmed_result_and_streams(self):
        from django.db.backends.postgresql.base import DatabaseWrapper
        from django.db.models.query import QuerySet
        from content_factory.run_read_projection import iter_staff_alert_runs
        from workflow_runs.models import ContentFactoryRun

        db = DatabaseWrapper({"NAME": "synthetic"})
        received = []

        def setup_iterator(queryset, *, chunk_size):
            sql, params = queryset.query.get_compiler(connection=db).as_sql()
            received.append((sql, params, chunk_size))
            yield {"pk": 1, "_projected_result": {"failure": {"code": "STOP"}}}

        with (patch("content_factory.run_read_projection.connections", {"default": db}),
              patch.object(QuerySet, "iterator", setup_iterator)):
            run, = iter_staff_alert_runs(ContentFactoryRun.objects.order_by("organization_id", "pk"))
        (sql, params, size), = received
        self.assertEqual(size, 50)
        self.assertIn("jsonb_typeof", sql)
        self.assertIn('."result" - ', sql)
        self.assertNotIn('."result" AS "result"', sql)
        self.assertIn("startup_monthly_update", params)
        omitted, = (value for value in params if isinstance(value, list))
        self.assertIn("completed_review_shards", omitted)
        self.assertIn("evidence_snapshots", omitted)
        self.assertNotIn("failure", omitted)
        self.assertEqual(run.result, {"failure": {"code": "STOP"}})
