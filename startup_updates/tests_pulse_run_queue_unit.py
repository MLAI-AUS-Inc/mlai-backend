"""Pulse past-month reliability: liveness, honest retry, queueing, notices. No database or network."""

from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from startup_updates import pulse_notifications, run_queue
from startup_updates.execution import resume_refusal
from startup_updates.revisions import PulseConflict, RevisionConflict


NOW = datetime(2026, 12, 4, 10, 0, tzinfo=dt_timezone.utc)


def run(status="running", *, minutes_quiet=0, heartbeat_minutes=None, request=None, meta=None, resume_available=False,
        workflow="startup_monthly_update", organization_id=7):
    heartbeat = NOW - timedelta(minutes=heartbeat_minutes) if heartbeat_minutes is not None else None
    valley_meta = dict(meta or {})
    if heartbeat is not None:
        valley_meta["last_heartbeat_at"] = heartbeat.isoformat()
    return Obj(
        run_id="run-1", workflow=workflow, status=status, run_request=dict(request or {}),
        result={"_valley_meta": valley_meta}, updated_at=NOW - timedelta(minutes=minutes_quiet),
        resume_available=resume_available, organization_id=organization_id, organization=None,
    )


class LivenessTests(SimpleTestCase):
    def test_a_heartbeat_keeps_a_long_step_alive(self):
        quiet_but_beating = run(minutes_quiet=20, heartbeat_minutes=1)
        self.assertFalse(run_queue.is_stalled(quiet_but_beating, now=NOW))
        self.assertEqual(run_queue.last_activity_at(quiet_but_beating), NOW - timedelta(minutes=1))

    def test_three_silent_minutes_is_a_stall(self):
        self.assertTrue(run_queue.is_stalled(run(minutes_quiet=4, heartbeat_minutes=4), now=NOW))
        self.assertFalse(run_queue.is_stalled(run(minutes_quiet=2), now=NOW))

    def test_held_and_ended_runs_are_never_stalled(self):
        held = run("queued", minutes_quiet=60, request={"pulse_queue": {"held": True}})
        self.assertFalse(run_queue.is_stalled(held, now=NOW))
        self.assertFalse(run_queue.is_stalled(run("failed", minutes_quiet=60), now=NOW))

    def test_waiting_run_is_resent_when_dispatch_failed_or_was_never_picked_up(self):
        failed_dispatch = run("queued", minutes_quiet=0, meta={"dispatch_status": "failed"})
        self.assertTrue(run_queue.needs_redispatch(failed_dispatch, now=NOW))
        fresh = run("queued", minutes_quiet=0, meta={"last_dispatch_attempt_at": NOW.isoformat()})
        self.assertFalse(run_queue.needs_redispatch(fresh, now=NOW))
        old = run("queued", minutes_quiet=0, meta={"last_dispatch_attempt_at": (NOW - timedelta(minutes=2)).isoformat()})
        self.assertTrue(run_queue.needs_redispatch(old, now=NOW))

    def test_automatic_retry_time_is_reported_until_the_limit(self):
        due = (NOW + timedelta(minutes=12)).isoformat()
        stopped = run("failed", resume_available=True,
                      meta={"dead_letters": [{"next_retry_at": due, "retryable": True}], "automatic_recovery_count": 2})
        self.assertEqual(run_queue.automatic_retry(stopped), {"nextRetryAt": due, "automaticRetriesLeft": 3})
        exhausted = run("failed", resume_available=True,
                        meta={"dead_letters": [{"next_retry_at": due}], "automatic_recovery_count": 5})
        self.assertIsNone(run_queue.automatic_retry(exhausted))
        resolved = run("failed", resume_available=True, meta={"dead_letters": [{"next_retry_at": due, "resolved": True}]})
        self.assertIsNone(run_queue.automatic_retry(resolved))

    def test_liveness_payload_shape(self):
        with patch.object(run_queue, "queue_position", return_value=None):
            payload = run_queue.liveness_payload(run("queued", minutes_quiet=5), now=NOW)
        self.assertEqual(set(payload), {"lastActivityAt", "stalled", "waitingToStart", "held", "queuePosition",
                                        "nextRetryAt", "automaticRetriesLeft", "queuePausedByRunId"})
        self.assertTrue(payload["stalled"])
        self.assertTrue(payload["waitingToStart"])


class SelfHealTests(SimpleTestCase):
    def test_a_stalled_run_is_resent_at_most_once_a_minute(self):
        stalled = run(minutes_quiet=5)
        with patch.object(run_queue, "_dispatch") as dispatch, \
                patch.object(run_queue.cache, "add", side_effect=[True, False]):
            self.assertTrue(run_queue.self_heal(stalled, now=NOW))
            self.assertFalse(run_queue.self_heal(stalled, now=NOW))
        dispatch.assert_called_once_with(stalled)

    def test_a_healthy_run_is_left_alone_and_errors_never_escape(self):
        with patch.object(run_queue, "_dispatch") as dispatch:
            self.assertFalse(run_queue.self_heal(run(minutes_quiet=0), now=NOW))
        dispatch.assert_not_called()
        with patch.object(run_queue, "needs_redispatch", side_effect=RuntimeError("boom")):
            self.assertFalse(run_queue.self_heal(run(minutes_quiet=5), now=NOW))

    def test_an_ended_run_releases_the_next_queued_month(self):
        ended = run("completed")
        with patch.object(run_queue, "promote_after_run_ended") as promote, \
                patch.object(run_queue.cache, "add", return_value=True):
            self.assertFalse(run_queue.self_heal(ended, now=NOW))
        promote.assert_called_once_with(ended)


class ResumeRefusalTests(SimpleTestCase):
    def test_try_again_is_only_offered_when_the_claim_would_succeed(self):
        self.assertEqual(resume_refusal(run("denied")), "This run cannot resume.")
        self.assertEqual(resume_refusal(run("failed", resume_available=False)), "Explicit safe recovery is required.")
        held = run("queued", request={"pulse_queue": {"held": True}})
        self.assertIn("waiting", resume_refusal(held))

    def test_resume_is_refused_when_the_founder_edited_the_draft(self):
        stopped = run("failed", resume_available=True, request={"update_id": 5, "base_revision": 10})
        drafts = MagicMock()
        drafts.filter.return_value.first.return_value = Obj(current_revision_id=11)
        with patch("startup_updates.models.MonthlyUpdateDraft.objects", drafts):
            self.assertIn("draft changed", resume_refusal(stopped))
        drafts.filter.return_value.first.return_value = Obj(current_revision_id=10)
        with patch("startup_updates.models.MonthlyUpdateDraft.objects", drafts):
            self.assertIsNone(resume_refusal(stopped))


class ConflictCodeTests(SimpleTestCase):
    def test_conflicts_carry_a_stable_code_and_stay_revision_conflicts(self):
        error = PulseConflict("Another update is being drafted.", "pulse_run_in_progress")
        self.assertIsInstance(error, RevisionConflict)
        self.assertEqual(error.status_code, 409)
        self.assertEqual(str(error.detail["code"]), "pulse_run_in_progress")
        self.assertEqual(str(error.detail["detail"]), "Another update is being drafted.")


class HoldTests(SimpleTestCase):
    def test_hold_marker_round_trip(self):
        marker = run_queue.hold_payload("run-0")
        self.assertTrue(run_queue.is_held(Obj(run_request={"pulse_queue": marker})))
        self.assertEqual(marker["behind"], "run-0")
        self.assertFalse(run_queue.is_held(Obj(run_request={})))
        self.assertFalse(run_queue.is_held(Obj(run_request={"pulse_queue": "yes"})))


class NoticeTests(SimpleTestCase):
    def test_outcomes(self):
        self.assertEqual(pulse_notifications.outcome(run("completed")), "ready")
        self.assertEqual(pulse_notifications.outcome(run("failed")), "attention")
        self.assertIsNone(pulse_notifications.outcome(run("running")))
        due = (NOW + timedelta(minutes=10)).isoformat()
        retrying = run("failed", resume_available=True, meta={"dead_letters": [{"next_retry_at": due}]})
        self.assertIsNone(pulse_notifications.outcome(retrying))

    def test_copy_uses_the_month_and_plain_words(self):
        with patch("startup_updates.services.get_startup_update_run_target_month",
                   return_value=datetime(2026, 10, 1).date()):
            subject, body = pulse_notifications.copy(run("completed"), "ready")
            self.assertEqual(subject, "Your October update is ready")
            subject, body = pulse_notifications.copy(run("failed"), "attention")
            self.assertEqual(subject, "Your October draft needs attention")
        for text in (subject, body):
            self.assertNotIn("—", text)

    def test_event_ids_are_short_and_parse_back(self):
        identifier = pulse_notifications.event_id(7, "startup-update-" + "a" * 120, "ready", "dm")
        self.assertLess(len(identifier), 100)
        self.assertEqual(pulse_notifications._parse(Obj(event_id=identifier)), ("ready", "dm"))

    def test_link_opens_review_or_progress_for_the_month(self):
        company = Obj(pk="7c9e6679-7425-40de-944b-e07fc1f90ae7")
        ready = run("completed", request={"update_id": 42})
        with patch("startup_updates.services.get_startup_update_run_target_month",
                   return_value=datetime(2026, 10, 1).date()):
            link = pulse_notifications.pulse_link(ready, company, "ready")
            self.assertIn("/my-startup/updates?", link)
            self.assertIn("view=review", link)
            self.assertIn("update_id=42", link)
            self.assertIn("month=2026-10", link)
            link = pulse_notifications.pulse_link(run("failed"), company, "attention")
            self.assertIn("view=progress", link)
            self.assertIn("run_id=run-1", link)

    def test_an_agent_request_is_announced_like_a_run(self):
        from uuid import uuid4
        from startup_updates.models import PulseAgentRequest
        company = Obj(pk="7c9e6679-7425-40de-944b-e07fc1f90ae7")
        request = PulseAgentRequest(id=uuid4(), agent_name="Maek", month=datetime(2026, 12, 1).date(), state="saved", saved_update_id=42)
        self.assertEqual(pulse_notifications.outcome(request), "ready")
        subject, body = pulse_notifications.copy(request, "ready")
        self.assertEqual(subject, "Your December update is ready")
        self.assertIn("Maek finished drafting it", body)
        link = pulse_notifications.pulse_link(request, company, "ready")
        self.assertIn("update_id=42", link)
        self.assertIn("month=2026-12", link)
        identifier = pulse_notifications.agent_event_id(request, "attention", "email")
        self.assertLess(len(identifier), 100)
        self.assertEqual(pulse_notifications._parse(Obj(event_id=identifier)), ("attention", "email"))
        request.state, request.reason = "needs_you", "Maek asked you something in ChatGPT."
        self.assertEqual(pulse_notifications.outcome(request), "attention")
        self.assertEqual(pulse_notifications.copy(request, "attention")[1], request.reason)
        for state in ("waiting", "superseded"):
            request.state = state
            self.assertIsNone(pulse_notifications.outcome(request))

    def test_disabled_by_default(self):
        with self.settings(PULSE_RUN_NOTIFICATIONS_ENABLED=False):
            self.assertEqual(pulse_notifications.enqueue(), {"status": "disabled"})
            self.assertEqual(pulse_notifications.drain(), {"status": "disabled"})


class RunsEndpointTests(SimpleTestCase):
    def test_new_routes_resolve(self):
        from django.urls import resolve
        from community_chat.startups.runs import AcknowledgeRunView, RunsView
        self.assertIs(resolve("/runs/", urlconf="community_chat.startups.urls").func.view_class, RunsView)
        self.assertIs(resolve("/runs/abc/acknowledge/", urlconf="community_chat.startups.urls").func.view_class,
                      AcknowledgeRunView)

    def test_phase_names_the_state_each_app_shows(self):
        from community_chat.startups.runs import phase
        base = {"held": False, "status": "running", "nextRetryAt": None}
        self.assertEqual(phase(Obj(status="queued"), {**base, "held": True}), "queued")
        self.assertEqual(phase(Obj(status="queued"), base), "waiting")
        self.assertEqual(phase(Obj(status="running"), base), "drafting")
        self.assertEqual(phase(Obj(status="completed"), base), "ready")
        self.assertEqual(phase(Obj(status="cancelled"), base), "cancelled")
        self.assertEqual(phase(Obj(status="failed"), {**base, "status": "failed"}), "needs_attention")
        self.assertEqual(phase(Obj(status="failed"), {**base, "status": "failed", "nextRetryAt": "x"}), "drafting")
