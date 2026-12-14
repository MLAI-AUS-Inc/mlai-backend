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
        ContentFactoryRun.objects.create(
            run_id="held-pulse", workflow="startup_monthly_update", status="queued",
            run_request={"pulse_queue": {"held": True, "behind": first.run_id}},
        )
        ContentFactoryRun.objects.create(
            run_id="backend-owned-pulse", workflow="startup_monthly_update", status="running",
            result={"run_owner_v1": {"owner": "backend"}},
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


@override_settings(ROO_API_KEY="synthetic-ops")
class PulseOpsTests(TestCase):
    base = "/api/v1/integrations/startup-updates"
    due = {"step_key": "review", "next_retry_at": "2000-01-01T00:00:00+00:00"}

    def setUp(self):
        from django.contrib.auth import get_user_model
        from organizations.models import Organization
        from startup_updates.models import StartupProfile, UserStartupBinding

        self.client = APIClient()
        self.client.credentials(HTTP_X_API_KEY="synthetic-ops")
        self.org = Organization.objects.create(name="Synthetic ops", domain="ops.example.invalid")
        StartupProfile.objects.create(organization=self.org)
        user = get_user_model().objects.create_user(email="ops@example.invalid")
        binding = UserStartupBinding.objects.create(user=user, organization=self.org)
        self.run = ContentFactoryRun.objects.create(
            run_id="ops-first", workflow="startup_monthly_update", status="running", organization=self.org,
            domain=self.org.domain, current_step="review",
            run_request={"organization_id": self.org.pk, "binding_id": binding.pk, "input_sources": ["manual_documents"]},
            result={"evidence": "x" * (1024**2), "_valley_meta": {
                "preserved": 42, "dead_letters": [{"error": "context_length_exceeded"}, self.due]}},
        )

    def decide(self, **body):
        return self.client.post(f"{self.base}/runs/{self.run.run_id}/dead-letter-recovery",
                                body or {"max_replays": 1}, format="json")

    def test_compact_candidates_exclude_closed_empty_and_other_workflows(self):
        for name, workflow, state, letters in [
            ("second", "startup_monthly_update", "blocked", [self.due]),
            ("empty", "startup_monthly_update", "queued", []),
            ("disabled", "startup_monthly_update", "running", [{"retryable": False}]),
            ("resolved", "startup_monthly_update", "running", [{"resolved": True}]),
            ("closed", "startup_monthly_update", "cancelled", [self.due]),
            ("different", "another_workflow", "running", [self.due]),
        ]:
            ContentFactoryRun.objects.create(run_id=name, workflow=workflow, status=state,
                                            result={"_valley_meta": {"dead_letters": letters}})
        params = {"view": "dead_letters", "limit": 1}
        first = self.client.get(f"{self.base}/open-runs", params)
        self.assertEqual(first.data, {"view": "dead_letters", "count": 1, "runs": [{"run_id": "ops-first"}],
                                      "next_cursor": self.run.pk})
        second = self.client.get(f"{self.base}/open-runs", {**params, "after_id": first.data["next_cursor"]})
        self.assertEqual(second.data["runs"], [{"run_id": "second"}])
        self.assertIsNone(second.data["next_cursor"])

    def test_held_run_is_excluded_even_with_due_retry_metadata(self):
        self.run.run_request["pulse_queue"] = {"held": True, "behind": "another-pulse"}
        self.run.save(update_fields=["run_request"])
        page = self.client.get(f"{self.base}/open-runs", {"view": "dead_letters"})
        self.assertEqual(page.data["runs"], [])
        self.assertEqual(self.decide().data, {"enqueue": False, "step_key": ""})

    def test_active_decision_patches_only_retry_metadata_and_rechecks_on_repeat(self):
        self.assertEqual(self.decide(max_replays=False).status_code, 400)
        decision = self.decide().data
        self.assertTrue(decision["enqueue"])
        self.assertEqual(decision["step_key"], "review")
        self.assertEqual(self.decide().data, {"enqueue": False, "step_key": ""})
        self.run.refresh_from_db()
        letter = self.run.result["_valley_meta"]["dead_letters"][1]
        self.assertNotIn("replay_count", letter)
        # A lost delivery can be retried after its reservation expires.
        letter.update(next_retry_at=self.due["next_retry_at"])
        self.run.save(update_fields=["result"])
        second = self.decide().data
        self.assertNotEqual(second["delivery_token"], decision["delivery_token"])
        for token in [decision["delivery_token"], second["delivery_token"], second["delivery_token"]]:
            self.assertEqual(self.decide(delivery_token=token).data, {"enqueue": False, "step_key": ""})
        self.assertFalse(self.decide().data["enqueue"])
        self.run.refresh_from_db()
        self.assertEqual(self.run.result["evidence"], "x" * (1024**2))
        meta = self.run.result["_valley_meta"]
        self.assertEqual(meta["preserved"], 42)
        self.assertFalse(meta["dead_letters"][0]["retryable"])
        self.assertEqual(meta["dead_letters"][1]["replay_count"], 1)
        self.assertFalse(meta["dead_letters"][1]["retryable"])

    def test_superseded_terminal_run_retires_the_retry_without_touching_pins(self):
        self.run.status, self.run.resume_available = "failed", True
        pins = {"2026-11-01": {"revision_id": 999}}
        self.run.run_request["saved_revisions"] = pins
        self.run.save()
        stopped_at = self.run.updated_at

        for _ in range(2):
            self.assertEqual(self.decide().data, {"enqueue": False, "step_key": ""})
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "failed")
        self.assertEqual(self.run.updated_at, stopped_at)
        self.assertEqual(self.run.run_request["saved_revisions"], pins)
        letter = self.run.result["_valley_meta"]["dead_letters"][1]
        self.assertEqual(letter["resolution"], "superseded")
        self.assertTrue(letter["resolved"])
        self.assertFalse(letter["retryable"])
        self.assertEqual(self.client.get(f"{self.base}/open-runs", {"view": "dead_letters"}).data["runs"], [])

    def test_valid_terminal_claim_cannot_readmit_on_repeat(self):
        self.run.status, self.run.resume_available = "failed", True
        self.run.save()
        self.assertEqual(self.decide().data, {"enqueue": True, "step_key": "review"})
        self.assertFalse(self.decide().data["enqueue"])
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "queued")
        self.assertEqual(self.run.result["_valley_meta"]["automatic_recovery_count"], 1)

    def test_dispatch_checks_only_requested_month_and_domain(self):
        from startup_updates.models import MonthlyUpdateDraft

        MonthlyUpdateDraft.objects.create(organization=self.org, month="2026-11-01")
        url = f"{self.base}/drafts"
        params = {"domain": self.org.domain, "dispatch_month": "2026-11-01"}
        self.assertEqual(self.client.get(url, params).data, {
            "domain": self.org.domain, "has_draft": True, "has_open_run": True})
        self.run.status = "completed"
        self.run.save(update_fields=["status"])
        self.assertEqual(self.client.get(url, {**params, "dispatch_month": "2026-10-01"}).data, {
            "domain": self.org.domain, "has_draft": False, "has_open_run": False})
        self.assertEqual(self.client.get(url, {**params, "dispatch_month": "2026-11-17"}).status_code, 400)
        self.client.credentials()
        self.assertIn(self.client.get(url, params).status_code, {401, 403})
        self.assertIn(self.decide().status_code, {401, 403})
