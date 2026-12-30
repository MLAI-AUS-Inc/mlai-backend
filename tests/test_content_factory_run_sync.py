import json
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import SimpleTestCase, TestCase
from rest_framework import status
from rest_framework.test import APIClient

from organizations.models import Organization
from startup_updates.models import UserStartupBinding
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

User = get_user_model()
# What a founder's article is asked for with: written, and kept in MLAI Chat.
DRAFT = {"delivery_mode": "content_only", "delivery_mode_confirmed": True, "saved_article": True}


class ContentFactoryRunSyncTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.api_key = "test_roo_key"
        os.environ["ROO_API_KEY"] = self.api_key
        os.environ["INTERNAL_API_KEY"] = self.api_key

        from django.conf import settings

        settings.ROO_API_KEY = self.api_key
        settings.INTERNAL_API_KEY = self.api_key
        self.client.credentials(HTTP_X_API_KEY=self.api_key)
        self.user = User.objects.create_user(email="test@example.com", password="password")

    def test_run_sync_accepts_reduced_or_extended_payload(self):
        payload = {
            "run_id": "run-sync-1",
            "workflow": "auto_discovery",
            "status": "queued",
            "current_step": "load_context",
            "artifact_root": "/tmp/content-factory-runs/run-sync-1",
            "step_order": ["load_context", "finalize"],
            "started_at": "2026-03-08T09:05:57+00:00",
            "updated_at": "2026-03-08T09:05:58+00:00",
            "acceptance_summary": {"build_verified": False},
            "verification_summary": {},
            "approval_state": "not_required",
            "resume_available": True,
            "error": None,
            "result": None,
            "run_request": {"domain": "mlai.au"},
            "run_request_path": "/tmp/content-factory-runs/run-sync-1/RUN_REQUEST.json",
            "step_states": {
                "load_context": {
                    "name": "load_context",
                    "required": True,
                    "status": "completed",
                    "attempts": 1,
                    "attempt_history": [],
                }
            },
        }

        response = self.client.put(
            "/api/content-factory/runs/run-sync-1/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        run = ContentFactoryRun.objects.get(run_id="run-sync-1")
        self.assertEqual(run.workflow, "auto_discovery")
        self.assertEqual(run.run_request.get("domain"), "mlai.au")

    def test_what_we_note_about_a_run_outlives_what_the_worker_says_of_it(self):
        """What a founder chose of a research, what we paid back and who was told: the worker knows nothing of it."""
        ours = {
            "island_research_selection": {"selected_ids": ["native-plants"]},
            "island_research_refunded": True,
            "refunded_points": 2,
            "ops_alerts": {"run_terminal": {"state": "sent"}},
        }
        run = ContentFactoryRun.objects.create(
            run_id="run-with-our-notes-1",
            workflow="auto_discovery",
            domain="mlai.au",
            status=ContentFactoryRunStatus.AWAITING_CONFIRMATION,
            current_step="rank_topics",
            result={"status": "awaiting_confirmation", **ours},
        )
        payload = {
            "run_id": run.run_id,
            "workflow": run.workflow,
            "domain": run.domain,
            "status": run.status,
            "current_step": run.current_step,
            "result": {"status": "awaiting_confirmation", "topic_candidates": [{"id": "0", "title": "First"}], "ops_alerts": {}},
            "step_states": {},
        }

        first = self.client.put(
            f"/api/content-factory/runs/{run.run_id}/",
            payload,
            format="json",
        )
        run.refresh_from_db()
        first_updated_at = run.updated_at

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(run.result["topic_candidates"][0]["title"], "First")
        self.assertEqual({key: run.result.get(key) for key in ours}, ours)

        second = self.client.put(
            f"/api/content-factory/runs/{run.run_id}/",
            payload,
            format="json",
        )
        run.refresh_from_db()

        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["sync_status"], "unchanged")
        self.assertEqual(run.updated_at, first_updated_at)

        from content_factory.vibe_marketing_views import _sync_local_run_from_remote

        _sync_local_run_from_remote(
            run,
            {
                "workflow": run.workflow,
                "status": run.status,
                "current_step": run.current_step,
                "result": {"status": "awaiting_confirmation", "topic_candidates": [{"id": "0", "title": "Second"}]},
            },
        )
        run.refresh_from_db()

        self.assertEqual(run.result["topic_candidates"][0]["title"], "Second")
        self.assertEqual({key: run.result.get(key) for key in ours}, ours)

    def test_run_sync_accepts_active_article_retry_and_clears_resolved_blocker_fields(self):
        run = ContentFactoryRun.objects.create(
            run_id="article-retry-sync-1",
            workflow="confirmed_topic",
            domain="coworkadelaide.com.au",
            status=ContentFactoryRunStatus.BLOCKED,
            current_step="collect_research_bundle",
            error="Too few sources could be read.",
            run_request=DRAFT,
            result={
                "status": "blocked",
                "error_code": "INSUFFICIENT_SOURCE_SUPPORT",
                "blocking_reason": "The search service did not answer.",
                "repair_status": "required",
                "requires_user_action": True,
                "next_action": "resume",
            },
        )

        response = self.client.put(
            f"/api/content-factory/runs/{run.run_id}/",
            {
                "run_id": run.run_id,
                "workflow": run.workflow,
                "domain": run.domain,
                "status": "running",
                "current_step": "plan_article",
                "error": "Too few sources could be read.",
                "result": {
                    "status": "running",
                    "precondition_recovered": True,
                    "error_code": "INSUFFICIENT_SOURCE_SUPPORT",
                    "blocking_reason": "The search service did not answer.",
                    "repair_status": "required",
                    "requires_user_action": True,
                    "next_action": "resume",
                },
                "step_states": {},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["sync_status"], "updated")
        run.refresh_from_db()
        self.assertEqual(run.status, ContentFactoryRunStatus.RUNNING)
        self.assertEqual(run.current_step, "plan_article")
        self.assertEqual(run.error, "")
        for key in (
            "error_code",
            "blocking_reason",
            "repair_status",
            "requires_user_action",
            "next_action",
        ):
            self.assertNotIn(key, run.result)

    def test_run_sync_does_not_resurrect_unrelated_workflow_with_article_recovery_signal(self):
        run = ContentFactoryRun.objects.create(
            run_id="research-stale-recovery-sync-1",
            workflow="auto_discovery",
            domain="coworkadelaide.com.au",
            status=ContentFactoryRunStatus.BLOCKED,
            current_step="collect_sources",
            error="Research found no viable opportunities.",
            result={"status": "blocked", "error_code": "NO_OPPORTUNITIES"},
        )

        response = self.client.put(
            f"/api/content-factory/runs/{run.run_id}/",
            {
                "run_id": run.run_id,
                "workflow": run.workflow,
                "domain": run.domain,
                "status": "running",
                "current_step": "collect_sources",
                "result": {"status": "running", "precondition_recovered": True},
                "step_states": {},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["sync_status"], "ignored_terminal_state")
        run.refresh_from_db()
        self.assertEqual(run.status, ContentFactoryRunStatus.BLOCKED)
        self.assertEqual(run.error, "Research found no viable opportunities.")
        self.assertEqual(run.result["error_code"], "NO_OPPORTUNITIES")

    def test_run_sync_does_not_resurrect_article_from_legacy_retry_markers(self):
        legacy_payloads = (
            {"is_current_attempt": True},
            {"repaired": True},
            {"repair_requested": True},
            {"attempt_number": 2},
            {"resume_generation": 2},
            {"previous_status": "precondition_failed"},
        )
        for index, legacy_marker in enumerate(legacy_payloads):
            with self.subTest(legacy_marker=legacy_marker):
                run = ContentFactoryRun.objects.create(
                    run_id=f"article-stale-retry-sync-{index}",
                    workflow="confirmed_topic",
                    domain="coworkadelaide.com.au",
                    status=ContentFactoryRunStatus.BLOCKED,
                    current_step="collect_research_bundle",
                    error="Too few sources could be read.",
                    run_request=DRAFT,
                    result={"status": "blocked", "error_code": "INSUFFICIENT_SOURCE_SUPPORT"},
                )
                response = self.client.put(
                    f"/api/content-factory/runs/{run.run_id}/",
                    {
                        "run_id": run.run_id,
                        "workflow": run.workflow,
                        "domain": run.domain,
                        "status": "running",
                        "current_step": "plan_article",
                        "result": {"status": "running", **legacy_marker},
                        "step_states": {},
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["sync_status"], "ignored_terminal_state")
                run.refresh_from_db()
                self.assertEqual(run.status, ContentFactoryRunStatus.BLOCKED)
                self.assertEqual(run.result["error_code"], "INSUFFICIENT_SOURCE_SUPPORT")

    def test_research_shortfall_serialization_is_honest_and_not_resumable(self):
        from content_factory.vibe_marketing_views import _serialize_run

        run = ContentFactoryRun.objects.create(
            run_id="research-shortfall-serialize-1",
            workflow="confirmed_topic",
            domain="golden-vite-router-baseline.com",
            status=ContentFactoryRunStatus.FAILED,
            current_step="collect_research_bundle",
            resume_available=False,
            # A stale poll may have overwritten run.error with the raw internal phrasing.
            error="Collected only 3 usable research sources for 'react router'; need at least 4.",
            result={
                "status": "failed",
                "error_code": "INSUFFICIENT_SOURCE_SUPPORT",
                "diagnostics": {"usable_source_count": 3, "minimum_usable_sources": 4},
            },
        )

        for mode in ("status", "full"):
            payload = _serialize_run(run, mode=mode)
            message = payload["errors"][0]
            # Honest, actionable copy regardless of the raw run.error text.
            self.assertIn("too narrow", message)
            self.assertIn("3 of the 4", message)
            self.assertIn("broader", message.lower())
            self.assertNotIn("Collected only", message)
            # No blind Resume/Retry affordance for a deterministic content shortfall.
            self.assertFalse(payload["resumeAvailable"])
            self.assertFalse(payload["retryAvailable"])
            self.assertEqual(payload["errorCode"], "INSUFFICIENT_SOURCE_SUPPORT")

    def test_resumable_insufficient_sources_shows_raw_message_not_too_narrow(self):
        from content_factory.vibe_marketing_views import _serialize_run

        # Same error_code, but resumable (transient scrape storm / ground_section):
        # "too narrow — try a broader topic" would be wrong, so the raw text passes through.
        run = ContentFactoryRun.objects.create(
            run_id="research-transient-serialize-1",
            workflow="confirmed_topic",
            domain="golden-vite-router-baseline.com",
            status=ContentFactoryRunStatus.FAILED,
            current_step="collect_research_bundle",
            resume_available=True,
            error="Collected only 3 usable research sources because several were rate limited; need at least 4.",
            result={
                "status": "failed",
                "error_code": "INSUFFICIENT_SOURCE_SUPPORT",
                "diagnostics": {"usable_source_count": 3, "minimum_usable_sources": 4},
            },
        )

        for mode in ("status", "full"):
            payload = _serialize_run(run, mode=mode)
            message = payload["errors"][0]
            self.assertNotIn("too narrow", message)
            self.assertIn("rate limited", message)
            self.assertTrue(payload["resumeAvailable"])

    def test_run_sync_sanitizes_nul_payload_before_persisting(self):
        response = self.client.put(
            "/api/content-factory/runs/run-sync-nul-1/",
            {
                "run_id": "run-sync-nul-1",
                "workflow": "auto_discovery",
                "status": "blocked",
                "current_step": "collect_sources",
                "error": "A page could not be read near \x00heading",
                "result": {
                    "status": "blocked",
                    "logs": "(!) \x00virtual-page and literal \\u0000 marker",
                    "diagnostics": {"error": "Page \x00entry failed"},
                },
                "step_order": ["collect_sources"],
                "step_states": {
                    "collect_sources": {
                        "name": "collect_sources",
                        "required": True,
                        "status": "blocked",
                        "attempts": 1,
                        "message": "Reader saw \x00page/heading",
                        "error": "Unable to read \\u0000page",
                        "artifacts": ["logs/\x00sources.txt"],
                        "attempt_history": [
                            {
                                "attempt": 1,
                                "status": "blocked",
                                "message": "Attempt saw \x00page",
                                "error": "Attempt failed at \\u0000page",
                                "artifacts": [{"path": "logs/\x00attempt.txt"}],
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        run = ContentFactoryRun.objects.get(run_id="run-sync-nul-1")
        step = run.steps.get(step_key="collect_sources")
        attempt = step.attempt_history.get(attempt=1)
        persisted = json.dumps(
            {
                "result": run.result,
                "error": run.error,
                "step_message": step.message,
                "step_error": step.error,
                "step_artifacts": step.artifacts,
                "attempt_message": attempt.message,
                "attempt_error": attempt.error,
                "attempt_artifacts": attempt.artifacts,
            }
        )

        self.assertNotIn("\x00", persisted)
        self.assertNotIn("\\u0000", persisted.lower())
        self.assertIn("[NUL]virtual-page", run.result["logs"])
        self.assertIn("[NUL]page/heading", step.message)
        self.assertIn("[NUL]page", attempt.error)

    def test_status_poll_sync_sanitizes_nul_payload_before_save(self):
        from content_factory.vibe_marketing_views import _sync_local_run_from_remote

        run = ContentFactoryRun.objects.create(
            run_id="run-poll-nul-1",
            workflow="auto_discovery",
            domain="mlai.au",
            status=ContentFactoryRunStatus.RUNNING,
            current_step="collect_sources",
            result={},
        )

        synced = _sync_local_run_from_remote(
            run,
            {
                "run_id": "run-poll-nul-1",
                "workflow": "auto_discovery",
                "status": "blocked",
                "current_step": "collect_sources",
                "error": "A page could not be read near \x00heading",
                "result": {
                    "status": "blocked",
                    "logs": "(!) \x00virtual-page",
                    "diagnostics": {"error": "The page included \\u0000text"},
                },
                "step_states": {
                    "collect_sources": {
                        "name": "collect_sources",
                        "status": "blocked",
                        "message": "Reader saw \x00page/heading",
                        "error": "Unable to read \\u0000page",
                    }
                },
            },
        )

        synced.refresh_from_db()
        step = synced.steps.get(step_key="collect_sources")
        persisted = json.dumps(
            {
                "result": synced.result,
                "error": synced.error,
                "step_message": step.message,
                "step_error": step.error,
            }
        )

        self.assertEqual(synced.status, ContentFactoryRunStatus.BLOCKED)
        self.assertNotIn("\x00", persisted)
        self.assertNotIn("\\u0000", persisted.lower())
        self.assertIn("[NUL]virtual-page", synced.result["logs"])
        self.assertIn("[NUL]page/heading", step.message)

    def test_run_sync_retries_transient_sqlite_lock(self):
        payload = {
            "run_id": "run-sync-lock-1",
            "workflow": "auto_discovery",
            "status": "queued",
            "step_states": {},
        }

        original_update_or_create = ContentFactoryRun.objects.update_or_create
        attempts = {"count": 0}

        def flaky_update_or_create(*args, **kwargs):
            if attempts["count"] == 0:
                attempts["count"] += 1
                raise OperationalError("database is locked")
            return original_update_or_create(*args, **kwargs)

        with patch("content_factory.service_views.ContentFactoryRun.objects.update_or_create", side_effect=flaky_update_or_create):
            with patch("content_factory.service_views.time.sleep"):
                response = self.client.put(
                    "/api/content-factory/runs/run-sync-lock-1/",
                    payload,
                    format="json",
                )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(ContentFactoryRun.objects.filter(run_id="run-sync-lock-1").exists())

    def test_run_sync_identical_payload_does_not_bump_updated_at(self):
        payload = {
            "run_id": "run-sync-unchanged-1",
            "workflow": "auto_discovery",
            "status": "blocked",
            "current_step": "collect_sources",
            "artifact_root": "/tmp/content-factory-runs/run-sync-unchanged-1",
            "step_order": ["collect_sources"],
            "acceptance_summary": {},
            "verification_summary": {},
            "approval_state": "not_required",
            "resume_available": True,
            "error": "Too few sources could be read.",
            "result": {
                "status": "blocked",
                "error": "Too few sources could be read.",
                "diagnostics": {"usable_source_count": 3},
            },
            "run_request": {"domain": "mlai.au"},
            "step_states": {
                "collect_sources": {
                    "name": "collect_sources",
                    "required": True,
                    "status": "blocked",
                    "attempts": 1,
                    "message": "Too few sources could be read.",
                    "attempt_history": [],
                }
            },
        }

        first = self.client.put(
            "/api/content-factory/runs/run-sync-unchanged-1/",
            payload,
            format="json",
        )
        run = ContentFactoryRun.objects.get(run_id="run-sync-unchanged-1")
        updated_at = run.updated_at
        second = self.client.put(
            "/api/content-factory/runs/run-sync-unchanged-1/",
            payload,
            format="json",
        )
        run.refresh_from_db()

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["sync_status"], "unchanged")
        self.assertEqual(run.updated_at, updated_at)

    def test_draft_results_returns_retryable_response_for_transient_sqlite_lock(self):
        organization = Organization.objects.create(name="Acme", domain="acme.com")
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            is_default_for_gmail=True,
        )
        ContentFactoryRun.objects.create(
            run_id="startup-update-lock-1",
            workflow="startup_monthly_update",
            domain="acme.com",
            status="running",
            current_step="draft_generation",
            step_order=["profile_resolution", "draft_generation", "groundedness_review"],
            run_request={
                "organization_id": organization.id,
                "binding_id": binding.id,
                "draft_months": ["2026-03-01"],
                "current_month": "2026-03-01",
                "target_month": "2026-03-01",
                "source_period_contract": "calendar_month_v1",
                "narrative_period": {
                    "start": "2026-03-01T00:00:00+00:00",
                    "end": "2026-04-01T00:00:00+00:00",
                    "timezone": "UTC",
                    "end_exclusive": True,
                },
            },
            result={},
        )

        pinned = self.client.post("/api/v1/integrations/startup-updates/runs/startup-update-lock-1/evidence-snapshot", {}, format="json")
        self.assertEqual(pinned.status_code, 200, pinned.data)
        pin = pinned.data["snapshots"]["2026-03-01"]
        with patch(
            "startup_updates.revisions.save_revision",
            side_effect=OperationalError("database is locked"),
        ):
            response = self.client.post(
                "/api/v1/integrations/startup-updates/runs/startup-update-lock-1/draft-results",
                {
                    "drafts": [
                        {
                            "month": "2026-03-01",
                            "snapshot_id": pin["snapshot_id"],
                            "expected_revision": pin["expected_revision"],
                            "status": "ready",
                            "structured_memo": {"title": "Acme Investor Update"},
                        }
                    ]
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["error"], "transient_database_lock")
        self.assertTrue(response.data["retryable"])
        self.assertGreaterEqual(response.data["retry_after_seconds"], 1)


class LookAtTheWriterTests(SimpleTestCase):
    """What our own look at the writer makes of an article that had stopped. No database."""

    WHY_IT_STOPPED = {
        "error": "The search service did not answer.",
        "error_code": "DATAFORSEO_UNAVAILABLE",
        "blocking_reason": "The search service did not answer.",
        "requires_user_action": True,
        "next_action": "resume",
        "retryable": True,
    }

    def setUp(self):
        self.run_ = ContentFactoryRun(
            run_id="article-looked-at-1",
            workflow="confirmed_topic",
            domain="coworkadelaide.com.au",
            status=ContentFactoryRunStatus.BLOCKED,
            current_step="collect_research_bundle",
            error="The search service did not answer.",
            run_request=DRAFT,
            result={"status": "blocked", **self.WHY_IT_STOPPED},
        )

    def look(self, **answer):
        """The run after the writer's answer, and how often it was saved."""
        from content_factory.vibe_marketing_views import _sync_local_run_from_remote_locked

        with patch.object(ContentFactoryRun, "save") as save:
            _sync_local_run_from_remote_locked(
                self.run_, {"run_id": self.run_.run_id, "workflow": self.run_.workflow, **answer}
            )
        return self.run_.status, self.run_.current_step, self.run_.error, save.call_count

    def test_an_article_that_is_tried_again_forgets_why_it_had_stopped(self):
        answers = (
            ("processing", {"result": {"status": "processing", "recovery": {"status": "resume_queued"}, **self.WHY_IT_STOPPED}}),
            ("queued", {"precondition_recovered": True, "recovery": {"status": "resume_queued"}}),
        )
        for said, more in answers:
            with self.subTest(said=said):
                self.setUp()
                expected = {"processing": ContentFactoryRunStatus.RUNNING, "queued": ContentFactoryRunStatus.QUEUED}[said]
                self.assertEqual(
                    self.look(status=said, current_step="plan_article", **more), (expected, "plan_article", "", 1)
                )
                self.assertFalse(set(self.WHY_IT_STOPPED) & set(self.run_.result), self.run_.result)
                self.assertEqual(self.run_.result["recovery"]["status"], "resume_queued")

    def test_only_a_new_try_wakes_an_article_that_had_stopped(self):
        before = (self.run_.status, self.run_.current_step, self.run_.error, 0)
        answer = {"status": "processing", "is_current_attempt": True, "attempt_number": 2}
        self.assertEqual(self.look(status="processing", current_step="plan_article", result=answer), before)
        self.assertEqual(self.run_.result["error_code"], "DATAFORSEO_UNAVAILABLE")

    def test_the_same_answer_twice_is_saved_once(self):
        answer = {
            "status": "failed",
            "current_step": "plan_article",
            "error": "The writer stopped.",
            "result": {"status": "failed", "error_code": "ARTICLE_PLAN_SCHEMA_MISMATCH"},
        }
        saved = [self.look(**answer), self.look(**answer)]
        self.assertEqual([each[:3] for each in saved], [(ContentFactoryRunStatus.FAILED, "plan_article", "The writer stopped.")] * 2)
        self.assertEqual([each[3] for each in saved], [1, 0])
