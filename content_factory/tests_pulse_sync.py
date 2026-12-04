"""ORM/wire regressions for Pulse acknowledgement and changed-row persistence."""
import copy
import json
from datetime import date
from pathlib import Path
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient
from startup_updates.evidence_contract import content_hash
from startup_updates.models import MonthlyEvidenceSnapshot, MonthlyUpdateDraft, MonthlyUpdateRevision, StartupProfile, UserStartupBinding
from workflow_runs.models import ContentFactoryRun
from organizations.models import Organization
from . import service_views as views


LEGACY_SYNC = (Path(__file__).parent / "test_fixtures/pulse_sync_main.py").read_text()


@override_settings(ROO_API_KEY="pulse-sync-synthetic-key")
class PulseSyncPersistenceTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Synthetic sync", domain="pulse-sync.invalid")
        self.client = APIClient()
        self.client.credentials(HTTP_X_API_KEY="pulse-sync-synthetic-key")
        self.sequence = json.loads((Path(__file__).parent / "test_fixtures/pulse_sync_sequence.json").read_text())

    def put(self, run_id, payload, *, ack=False):
        headers = {"HTTP_X_RUN_SYNC_RESPONSE": "ack"} if ack else {}
        return self.client.put(f"/api/content-factory/runs/{run_id}/", payload, format="json", **headers)

    def test_ack_and_legacy_responses_keep_their_wire_contracts(self):
        first = self.put("pulse-ack", self.sequence[0], ack=True)
        self.assertEqual(first.status_code, 201, first.data)
        keys = {"run_id", "workflow", "domain", "status", "current_step", "step_order", "run_request",
            "error", "resume_available", "created_at", "updated_at", "sync_status"}
        self.assertEqual(set(first.data), keys)
        full = self.put("pulse-ack", self.sequence[0])
        self.assertIn("result", full.data)
        self.assertIn("step_states", full.data)
        ContentFactoryRun.objects.filter(run_id="pulse-ack").update(status="failed")
        ignored = self.put("pulse-ack", self.sequence[0], ack=True)
        self.assertEqual(set(ignored.data), keys)
        self.assertEqual(ignored.data["sync_status"], "ignored_terminal_state")
        self.assertEqual(ignored.data["status"], "failed")
        ContentFactoryRun.objects.filter(run_id="pulse-ack").update(status="cancelled")
        cancelled = self.put("pulse-ack", self.sequence[0], ack=True)
        self.assertEqual(cancelled.status_code, 409)
        self.assertEqual(cancelled.data["error"], "run_cancelled")

    def test_full_response_includes_new_steps_and_attempts_and_omits_deleted_steps(self):
        self.assertEqual(self.put("pulse-full-relations", self.sequence[0]).status_code, 201)
        payload = copy.deepcopy(self.sequence[1])
        payload["step_order"].remove("relevance_classification")
        payload["step_states"].pop("relevance_classification")
        payload["step_order"].append("temporary_step")
        payload["step_states"]["temporary_step"] = {"status": "pending", "attempts": 0}
        response = self.put("pulse-full-relations", payload)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data["step_states"]), {"gmail_backfill", "temporary_step"})
        self.assertEqual(
            [row["attempt"] for row in response.data["step_states"]["gmail_backfill"]["attempt_history"]],
            [1, 2],
        )
        saved = self.client.get("/api/content-factory/runs/pulse-full-relations/")
        self.assertEqual(response.data["step_states"], saved.data["step_states"])

    def test_stale_worker_cannot_erase_acknowledgement_or_a_new_failure(self):
        payload = copy.deepcopy(self.sequence[0])
        run_id = "pulse-ops-ack"
        self.assertEqual(self.put(run_id, payload).status_code, 201)
        run = ContentFactoryRun.objects.get(run_id=run_id)
        original = {"step_key": "review", "error": "retry", "replay_count": 0}
        acknowledged = {**original, "ops_managed": True, "replay_count": 1, "retryable": False}
        run.result["_valley_meta"] = {"automatic_recovery_count": 2, "dead_letters": [acknowledged]}
        run.save(update_fields=["result"])
        payload["result"]["_valley_meta"] = {"dead_letters": [original, original]}
        self.assertEqual(self.put(run_id, payload).status_code, 200)
        run.refresh_from_db()
        meta = run.result["_valley_meta"]
        self.assertEqual(meta["dead_letters"], [acknowledged, original])
        self.assertEqual(meta["automatic_recovery_count"], 2)

    def test_identical_puts_with_truncated_attempt_history_write_no_step_or_attempt_rows(self):
        payload = copy.deepcopy(self.sequence[-1])
        payload["step_states"]["gmail_backfill"]["attempt_history"] = [
            {"attempt": i, "status": "completed", "message": f"Batch {i}"} for i in range(1, 21)]
        self.assertEqual(self.put("pulse-noop", payload).status_code, 201)
        payload["step_states"]["gmail_backfill"]["attempt_history"] = payload["step_states"]["gmail_backfill"]["attempt_history"][-10:]
        self.assertEqual(self.put("pulse-noop", payload).status_code, 200)
        with CaptureQueriesContext(connection) as queries:
            reply = self.put("pulse-noop", payload)
        self.assertEqual(reply.status_code, 200, reply.data)
        writes = [q["sql"] for q in queries.captured_queries if
            (q["sql"].startswith('UPDATE "content_factory_run_step') or
             q["sql"].startswith('INSERT INTO "content_factory_run_step'))]
        self.assertEqual(writes, [])
        run = ContentFactoryRun.objects.get(run_id="pulse-noop")
        self.assertEqual(run.steps.get(step_key="gmail_backfill").attempt_history.count(), 20)

    def rows(self, run_id):
        run = ContentFactoryRun.objects.get(run_id=run_id)
        core = {field.attname: getattr(run, field.attname) for field in run._meta.fields
            if field.name not in {"id", "run_id", "created_at", "updated_at"}}
        steps = []
        for step in run.steps.order_by("step_key"):
            state = {field.name: getattr(step, field.name) for field in step._meta.fields
                if field.name not in {"id", "run"}}
            state["attempt_history"] = [{field.name: getattr(attempt, field.name)
                for field in attempt._meta.fields if field.name not in {"id", "step", "created_at"}}
                for attempt in step.attempt_history.order_by("attempt")]
            steps.append(state)
        return core, steps

    def test_recorded_twenty_put_replay_matches_main_persistence_rows(self):
        namespace = vars(views).copy()
        exec(compile(LEGACY_SYNC, "main-persistence-oracle", "exec"), namespace)
        legacy = namespace["_sync_content_factory_run_snapshot"]
        for index, payload in enumerate(self.sequence):
            old = copy.deepcopy(payload)
            new = copy.deepcopy(payload)
            legacy(run_id="pulse-legacy", data=old, step_states=old["step_states"])
            response = self.put("pulse-current", new, ack=True)
            self.assertLess(response.status_code, 300, response.data)
            self.assertEqual(self.rows("pulse-current"), self.rows("pulse-legacy"), f"PUT {index+1}")
        self.assertFalse(ContentFactoryRun.objects.get(run_id="pulse-current").steps.filter(step_key="temporary_step").exists())


@override_settings(MLAI_API_KEY="pulse-worker-synthetic-key")
class PulseDraftHandoffTests(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Synthetic", domain="pulse-worker.invalid")
        user = get_user_model().objects.create_user(email="founder@pulse-worker.invalid")
        binding = UserStartupBinding.objects.create(user=user, organization=organization)
        StartupProfile.objects.create(organization=organization)
        self.month = date(2026, 8, 1)
        period = {"start": "2026-08-01T00:00:00+00:00", "end": "2026-09-01T00:00:00+00:00"}
        self.snapshot_payload = {
            "period": {"month": self.month.isoformat()},
            "source_period_contract": "calendar_month_v1",
            "narrative_period": period,
            "metrics": [],
            "events": [],
            "source_evidence": {"synthetic": {"output": "e" * (5 * 1024 * 1024)}},
        }
        snapshot = MonthlyEvidenceSnapshot.objects.create(
            organization=organization,
            month=self.month,
            content_hash=content_hash(self.snapshot_payload),
            payload=self.snapshot_payload,
        )
        self.draft = MonthlyUpdateDraft.objects.create(organization=organization, month=self.month)
        self.run = ContentFactoryRun.objects.create(
            organization=organization, workflow="startup_monthly_update", run_id="pulse-worker",
            domain=organization.domain, status="running", current_step="draft_generation",
            step_order=["draft_generation", "groundedness_review"],
            run_request={
                "organization_id": organization.pk,
                "binding_id": binding.pk,
                "update_id": self.draft.pk,
                "input_sources": [],
                "draft_months": [self.month.isoformat()],
                "target_month": self.month.isoformat(),
                "source_period_contract": "calendar_month_v1",
                "narrative_period": period,
                "evidence_snapshots": {
                    self.month.isoformat(): {"snapshot_id": snapshot.pk, "expected_revision": None},
                },
            },
        )
        step = self.run.steps.create(step_key="draft_generation", status="running", attempts=1)
        step.attempt_history.create(attempt=1, status="running")
        self.save_payload = {
            "drafts": [{
                "month": self.month.isoformat(),
                "snapshot_id": snapshot.pk,
                "expected_revision": None,
                "structured_memo": {"title": "Synthetic August update"},
            }],
        }
        self.api = APIClient()
        self.api.credentials(HTTP_X_API_KEY="pulse-worker-synthetic-key")
        self.claim_url = reverse("startup_updates_execution", args=[self.run.run_id])
        self.results_url = reverse("startup_updates_draft_results", args=[self.run.run_id])
        self.progress_url = f"/api/content-factory/runs/{self.run.run_id}/"
        self.token = self.claim()

    def test_heartbeat_only_touches_liveness_and_rejects_held_or_journal_owned_runs(self):
        from content_factory.run_ownership import OWNER_RESULT_KEY

        self.run.refresh_from_db()
        self.run.result["source_evidence"] = {"fixture": "original evidence"}
        self.run.save(update_fields=["result"])
        updated_at = self.run.updated_at
        headers = self.token
        response = self.api.patch(self.progress_url, {"transition": "heartbeat"}, format="json", **headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.run.refresh_from_db()
        self.assertEqual(self.run.updated_at, updated_at)
        self.assertEqual(self.run.result["source_evidence"], {"fixture": "original evidence"})
        self.assertEqual(self.run.result["_valley_meta"]["last_heartbeat_at"], response.data["last_heartbeat_at"])
        self.run.run_request["pulse_queue"] = {"held": True, "behind": "another-month"}
        self.run.save(update_fields=["run_request"])
        held = self.api.patch(self.progress_url, {"transition": "heartbeat"}, format="json", **headers)
        self.assertEqual(held.status_code, 409, held.data)
        self.run.run_request.pop("pulse_queue")
        self.run.result[OWNER_RESULT_KEY] = {"owner": "backend"}
        self.run.save(update_fields=["run_request", "result"])
        owned = self.api.patch(self.progress_url, {"transition": "heartbeat"}, format="json", **headers)
        self.assertEqual(owned.status_code, 409, owned.data)

    def claim(self):
        response = self.api.post(self.claim_url, {"owner": "synthetic-worker"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["draft_receipt_version"], 3)
        self.assertEqual(response.data["progress_protocol"], 1)
        return {"HTTP_X_PULSE_EXECUTION_TOKEN": str(response.data["token"])}

    def save(self):
        return self.api.post(
            self.results_url, self.save_payload, format="json", HTTP_X_PULSE_RECEIPT_VERSION="3", **self.token,
        )

    def test_compact_candidate_ack_keeps_the_canonical_candidates(self):
        base = f"/api/v1/integrations/startup-updates/runs/{self.run.run_id}"
        headers = {"HTTP_X_PULSE_RESULT_RESPONSE": "ack", **self.token}
        candidates = [{"include_decision": "include", "include_score": 1, "evidence_quality_score": 1,
                       "synthetic_detail": "evidence" * 50_000}]
        saved = self.api.post(f"{base}/curation-results", {"candidates": candidates}, format="json", **headers)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data, {"candidate_count": 1})
        review = self.api.post(f"{base}/founder-review/auto-approve", {}, format="json", **headers)
        self.assertEqual(review.status_code, 200, review.data)
        self.assertEqual(review.data, {
            "approved_count": 1, "maybe_count": 0, "background_count": 0, "excluded_count": 0,
        })
        self.run.refresh_from_db()
        self.assertEqual(self.run.result["update_candidates"],
                         [{**candidates[0], "founder_status": "auto_approved"}])

    def test_lost_save_ack_is_recoverable_without_resending_large_evidence(self):
        empty = self.api.get(self.results_url, {"receipt_version": 3}, **self.token)
        self.assertEqual(empty.data, {"drafts": []})
        first = self.save()
        self.assertEqual(first.status_code, 200, first.data)
        self.assertLess(len(first.content), 2048)

        # A restarted worker reads the committed pin instead of repeating generation.
        self.token = self.claim()
        refs = self.api.get(self.results_url, {"receipt_version": 3}, **self.token)
        self.assertEqual(refs.data, first.data)
        [reference] = refs.data["drafts"]
        revision_id = reference["revisionId"]
        transition = {"transition": "draft_saved", "revision_ids": [revision_id]}
        ack = self.api.patch(self.progress_url, transition, format="json", **self.token)
        self.assertEqual(ack.status_code, 200, ack.data)
        self.assertEqual(ack.data["current_step"], "groundedness_review")
        stage = self.run.steps.get(step_key="draft_generation")
        self.assertEqual(stage.status, "completed")
        self.assertEqual(stage.attempt_history.get(attempt=1).status, "completed")
        duplicate = self.api.patch(self.progress_url, transition, format="json", **self.token)
        self.assertEqual(duplicate.data, ack.data)
        review = self.api.get(self.results_url, {"receipt_version": 3, "revision_id": revision_id}, **self.token)
        self.assertEqual(review.status_code, 200)
        self.assertEqual(review.data["drafts"][0]["evidenceSnapshot"], self.snapshot_payload)
        self.assertEqual(self.save().data, first.data)
        verdict = {
            **self.save_payload["drafts"][0], "revision_id": revision_id,
            "revision_hash": reference["revisionHash"], "groundedness_status": "passed",
        }
        reviewed = self.api.post(
            self.results_url, {"drafts": [verdict]}, format="json",
            HTTP_X_PULSE_RECEIPT_VERSION="3", **self.token,
        )
        self.assertEqual(reviewed.data, first.data)
        self.assertEqual(MonthlyUpdateRevision.objects.filter(draft=self.draft).count(), 1)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.groundedness_status, "passed")
        self.run.refresh_from_db()
        self.assertEqual(self.run.current_step, "groundedness_review")

    def test_fenced_review_header_and_pages_use_the_original_committed_snapshot(self):
        payload = {**self.snapshot_payload, "manual_sources": {"documents": []},
                   "source_evidence": {"large": {"text": "hé" * 40000}}}
        snapshot = MonthlyEvidenceSnapshot.objects.create(organization_id=self.run.organization_id,
            month=self.month, payload=payload, content_hash=content_hash(payload))
        self.run.run_request["evidence_snapshots"][self.month.isoformat()]["snapshot_id"] = snapshot.pk
        self.run.save(update_fields=["run_request"])
        self.save_payload["drafts"][0]["snapshot_id"] = snapshot.pk
        saved = self.save()
        self.assertEqual(saved.status_code, 200, saved.data)
        reference, = saved.data["drafts"]
        params = {"receipt_version": 3, "revision_id": reference["revisionId"], "evidence_transport": "pages_v1"}
        header = self.api.get(self.results_url, params, **self.token)
        self.assertEqual(header.status_code, 200, header.data)
        record, = header.data["drafts"]
        self.assertEqual(record["evidencePagesVersion"], 1)
        self.assertNotIn("evidenceSnapshot", record)
        self.assertEqual(record["snapshotHash"], snapshot.content_hash)
        self.assertLess(len(header.content), 32000)

        import base64
        import json
        url = reverse("startup_updates_evidence_pages", args=[self.run.run_id])
        params = {"section": "source_evidence", "revision_id": reference["revisionId"],
                  "revision_hash": reference["revisionHash"]}
        self.assertEqual(self.api.get(url, {**params, "revision_hash": "0" * 64}, **self.token).status_code, 409)
        body = bytearray()
        while True:
            response = self.api.get(url, params, **self.token)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertLess(len(response.content), 65536)
            for item in response.data["entries"]:
                self.assertEqual(item["offset"], len(body))
                body.extend(base64.b64decode(item["data"]))
            if not response.data["nextCursor"]:
                break
            params["cursor"] = response.data["nextCursor"]
        self.assertEqual(json.loads(body), ["large", payload["source_evidence"]["large"]])
        self.claim()
        self.assertEqual(self.api.get(url, params, **self.token).status_code, 409)

    def test_archived_evidence_pages_match_logical_snapshot_and_missing_chunks_fail_closed(self):
        import base64
        import json
        from startup_updates.monthly_snapshot_archive import freeze, FRAGMENT_BYTES, MARKER

        sources = {f"entry-{index:02}/~🍃": {"text": str(index) * (2 * FRAGMENT_BYTES + index)}
                   for index in range(19)}
        documents = [{"text": "日本語" * FRAGMENT_BYTES, "id": "one"}, {"text": "last document", "id": "two"}]
        payload = {**self.snapshot_payload, "source_evidence": sources,
                   "manual_sources": {"documents": documents, "summary": "test"}}
        snapshot = freeze(self.run.organization, self.month, payload, receipts=iter(sorted(sources.items())),
                          documents=iter(documents))
        self.assertEqual(snapshot.content_hash, content_hash(payload))
        self.run.run_request["evidence_snapshots"][self.month.isoformat()]["snapshot_id"] = snapshot.pk
        self.run.save(update_fields=["run_request"])
        self.save_payload["drafts"][0]["snapshot_id"] = snapshot.pk
        saved = self.save()
        self.assertEqual(saved.status_code, 200, saved.data)
        ref, = saved.data["drafts"]
        url = reverse("startup_updates_evidence_pages", args=[self.run.run_id])
        pins = {"revision_id": ref["revisionId"], "revision_hash": ref["revisionHash"]}
        def read(section):
            params = {"section": section, **pins}
            entries, body = [], bytearray()
            while True:
                response = self.api.get(url, params, **self.token)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertLess(len(response.content), 65536)
                self.assertEqual(response.data["snapshotHash"], ref["snapshotHash"])
                for chunk in response.data["entries"]:
                    self.assertEqual(chunk["offset"], len(body))
                    body.extend(base64.b64decode(chunk["data"]))
                    if len(body) == chunk["length"]:
                        entries.append(json.loads(body))
                        body.clear()
                cursor = response.data["nextCursor"]
                if cursor is None:
                    self.assertFalse(body)
                    return dict(entries)
                params["cursor"] = cursor
        self.assertEqual(read("source_evidence"), sources)
        self.assertEqual(read("manual_documents"), dict(enumerate(documents)))
        self.assertNotIn(MARKER, read("metadata"))
        snapshot.evidence_fragments.filter(section="source_evidence", ordinal=0, offset=FRAGMENT_BYTES).delete()
        first = self.api.get(url, {"section": "source_evidence", **pins}, **self.token)
        response = self.api.get(url, {"section": "source_evidence", "cursor": first.data["nextCursor"], **pins}, **self.token)
        self.assertEqual(response.status_code, 409)

    def test_stale_worker_cannot_advance_or_report_failure(self):
        saved = self.save()
        self.assertEqual(saved.status_code, 200, saved.data)
        [reference] = saved.data["drafts"]
        previous = self.token
        self.token = self.claim()
        self.assertEqual(self.api.get(self.results_url, {"receipt_version": 3}, **previous).status_code, 409)
        self.assertEqual(self.api.patch(
            self.progress_url, {"transition": "checkpoint_rejected"}, format="json", **previous,
        ).status_code, 409)
        self.draft.refresh_from_db()
        MonthlyUpdateDraft.objects.filter(pk=self.draft.pk).update(current_revision=None)
        self.assertEqual(self.api.patch(
            self.progress_url, {"transition": "draft_saved", "revision_ids": [reference["revisionId"]]},
            format="json", **self.token,
        ).status_code, 409)

    def test_fenced_size_failure_stops_run_without_resending_checkpoint(self):
        rejected = self.api.patch(
            self.progress_url, {"transition": "checkpoint_rejected"}, format="json", **self.token,
        )
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "blocked")
        self.assertEqual(self.run.result["failure"]["code"], "PULSE_CHECKPOINT_TOO_LARGE")
        progress = self.api.get(reverse("startup_updates_run_status", args=[self.run.run_id]))
        self.assertEqual(progress.status_code, 200, progress.data)
        self.assertEqual(progress.data["terminal_state"], "failed")
        self.assertTrue(progress.data["can_retry"])
        replay = self.api.patch(
            self.progress_url, {"transition": "checkpoint_rejected"}, format="json", **self.token,
        )
        self.assertEqual(replay.data, rejected.data)

    def test_pulse_progress_never_mutates_a_backend_owned_run(self):
        from content_factory.run_ownership import OWNER_RESULT_KEY

        self.run.refresh_from_db()
        self.run.result[OWNER_RESULT_KEY] = {
            "schema_version": 1, "identity": {}, "authority": {"event_protocol": 1, "backend_facts": True},
        }
        self.run.save(update_fields=["result"])
        for progress in (
            {"transition": "draft_saved", "revision_ids": [9]},
            {"transition": "checkpoint_rejected"},
            {"transition": "stage_progress", "step": "draft_generation",
                "sequence": 1, "completed": 1, "total": 2, "unit": "periods"},
        ):
            with self.subTest(transition=progress["transition"]), CaptureQueriesContext(connection) as queries:
                response = self.api.patch(self.progress_url, progress, format="json", **self.token)
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data["detail"], "The backend owns progress for this run.")
                self.assertFalse(any(q["sql"].startswith("UPDATE ") for q in queries.captured_queries))

    def test_stage_progress_updates_one_step_without_rewriting_the_run(self):
        from startup_updates.stage_progress import stage_progress_marker

        progress = {
            "transition": "stage_progress", "step": "draft_generation",
            "sequence": 2, "completed": 2, "total": 4, "unit": "periods",
        }
        self.run.refresh_from_db()
        original_result = self.run.result
        last_updated = self.run.updated_at
        with CaptureQueriesContext(connection) as queries:
            response = self.api.patch(self.progress_url, progress, format="json", **self.token)
        self.assertEqual(response.status_code, 200, response.data)
        writes = [q["sql"] for q in queries.captured_queries if q["sql"].startswith("UPDATE ")]
        self.assertEqual(len(writes), 1)
        self.assertIn("content_factory_run_step", writes[0])
        self.run.refresh_from_db()
        self.assertEqual(self.run.result, original_result)
        self.assertEqual(self.run.updated_at, last_updated)

        delayed = self.api.patch(self.progress_url, {**progress, "sequence": 1, "completed": 1}, format="json", **self.token)
        self.assertEqual(delayed.status_code, 200, delayed.data)
        conflict = self.api.patch(self.progress_url, {**progress, "completed": 3}, format="json", **self.token)
        self.assertEqual(conflict.status_code, 409, conflict.data)
        observed = stage_progress_marker(self.run.steps.get(step_key="draft_generation").artifacts)
        self.assertEqual(observed["completed"], 2)
        self.assertEqual(observed["sequence"], 2)

        # Running the legacy full sync after a compact progress write must retain
        # the backend observation and reject a spoofed copy of its marker.
        fields = views._step_fields(0, {"artifacts": [{**observed, "completed": 99}]},
            pulse=True, existing_step=self.run.steps.get(step_key="draft_generation"))
        self.assertEqual(stage_progress_marker(fields["artifacts"])["completed"], 2)

        old = self.token
        self.token = self.claim()
        stale = self.api.patch(self.progress_url, {**progress, "sequence": 3}, format="json", **old)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.api.patch(self.progress_url, {**progress, "sequence": 1},
            format="json", **self.token).status_code, 200)
