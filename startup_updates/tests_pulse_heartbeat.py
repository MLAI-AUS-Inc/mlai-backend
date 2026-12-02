from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from workflow_runs.models import ContentFactoryRun


@override_settings(ROO_API_KEY="synthetic-pulse-heartbeat-key")
class PulseHeartbeatPageTests(TestCase):
    def test_projection_pages_active_runs_without_exposing_evidence(self):
        first = ContentFactoryRun.objects.create(
            run_id="first-pulse", workflow="startup_monthly_update", status="running",
            current_step="source_preflight",
            result={
                "source_evidence": {"fixture": "test-only evidence " * 10000},
                "_valley_meta": {"last_heartbeat_at": "2026-12-02T10:15:00Z", "dead_letters": [{"error": "private"}]},
                "preflight_retry_at": "2026-12-02T10:20:00Z",
            },
        )
        ContentFactoryRun.objects.create(run_id="completed-pulse", workflow="startup_monthly_update", status="completed")
        ContentFactoryRun.objects.create(
            run_id="due-pulse", workflow="startup_monthly_update", status="queued", current_step="groundedness_review",
        )
        client = APIClient()
        client.credentials(HTTP_X_API_KEY="synthetic-pulse-heartbeat-key")
        url = "/api/v1/integrations/startup-updates/open-runs"
        page = client.get(url, {"limit": 1, "view": "heartbeat"})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.data["next_cursor"], first.pk)
        self.assertLess(len(page.content), 512)
        self.assertEqual(page.data["runs"], [{
            "run_id": first.run_id, "workflow": first.workflow, "status": first.status, "current_step": first.current_step,
            "updated_at": first.updated_at,
            "result": {
                "_valley_meta": {"last_heartbeat_at": "2026-12-02T10:15:00Z"},
                "preflight_retry_at": "2026-12-02T10:20:00Z",
            },
        }])
        next_page = client.get(url, {"after_id": page.data["next_cursor"], "limit": 1, "view": "heartbeat"})
        self.assertIsNone(next_page.data["next_cursor"])
        self.assertEqual([run["run_id"] for run in next_page.data["runs"]], ["due-pulse"])
        default_page = client.get(url, {"limit": 1})
        self.assertIn("source_evidence", default_page.data["runs"][0]["result"])
