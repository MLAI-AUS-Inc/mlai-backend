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


class NoticeDeliveryTests(SimpleTestCase):
    """Synthetic outbox and transport, with no database or provider access."""

    def setUp(self):
        self.enterContext(self.settings(PULSE_RUN_NOTIFICATIONS_ENABLED=True))
        self.events = self.enterContext(patch("content_factory.models.ContentFactoryCallbackEvent.objects"))
        self.subject = self.enterContext(patch.object(pulse_notifications, "_subject_of", return_value=run("completed")))
        self.recipient = self.enterContext(patch.object(pulse_notifications, "recipient", return_value=(
            Obj(email="founder@example.test"), Obj(pk="7c9e6679-7425-40de-944b-e07fc1f90ae7"))))
        self.enterContext(patch("startup_updates.services.get_startup_update_run_target_month", return_value=NOW.date()))
        self.post = self.enterContext(patch("content_factory.website_notification_transport.post_email"))

    def rows(self, *ids):
        rows = [Obj(pk=pk, event_id=f"pulse-run:7:run-{pk}:ready:email", job_id=f"run-{pk}", created_at=NOW)
                for pk in ids]
        self.events.filter.return_value.filter.return_value.order_by.return_value = rows
        self.events.filter.return_value.filter.return_value.update.return_value = 1
        return rows

    def test_bad_lookup_does_not_stop_the_next_notice(self):
        self.rows(1, 2)
        self.subject.side_effect = [ValueError("invalid reference"), run("completed")]
        with self.assertLogs(pulse_notifications.logger, "WARNING") as logs:
            result = pulse_notifications.drain(NOW)
        self.assertEqual(result["retry"], 1)
        self.assertEqual(result["sent"], 1)
        self.assertNotIn("invalid reference", str(logs.output))
        self.post.assert_called_once()
        self.assertTrue(self.post.call_args.args[1].endswith("/run-2"))

    def test_a_recipient_lookup_failure_retries_without_guessing_a_recipient(self):
        self.rows(1)
        self.recipient.side_effect = ValueError("invalid binding")
        with self.assertLogs(pulse_notifications.logger, "WARNING"):
            self.assertEqual(pulse_notifications.drain(NOW)["retry"], 1)
        self.post.assert_not_called()

    def test_missing_recipient_changed_outcome_and_lost_claim_skip_delivery(self):
        self.rows(1, 2, 3, 4)
        self.events.filter.return_value.filter.return_value.update.side_effect = [0, 1, 1, 1]
        self.subject.side_effect = [None, run("completed"), run("running")]
        self.recipient.side_effect = [(None, None), self.recipient.return_value]
        self.assertEqual(pulse_notifications.drain(NOW)["skipped"], 3)
        self.assertEqual(self.subject.call_count, 3)
        self.post.assert_not_called()

    def test_dm_uses_one_event_for_the_founders_devices(self):
        row = self.rows(1)[0]
        row.event_id = "pulse-run:7:run-1:ready:dm"
        devices = ["b" * 64, "a" * 64]
        with (
            patch.object(pulse_notifications, "_devices", return_value=devices),
            patch("content_factory.website_notification_transport.open_dm",
                  return_value="7c9e6679-7425-40de-944b-e07fc1f90ae7") as open_dm,
            patch("content_factory.website_notification_transport.notifier_key"),
            patch("agent_runtime.native_crypto.sign_event", return_value={"id": "signed"}) as sign,
            patch("content_factory.website_notification_transport.post_event") as post,
        ):
            self.assertEqual(pulse_notifications.drain(NOW)["sent"], 1)
        self.assertEqual(open_dm.call_args.args[0], devices)
        self.assertEqual(sign.call_args.kwargs["tags"][-2:], [["p", device] for device in sorted(devices)])
        post.assert_called_once_with({"id": "signed"})
        self.post.assert_not_called()

    def test_transient_failure_defers_then_uses_the_same_email_key(self):
        from content_factory.website_notification_transport import NotificationTransportError

        self.rows(1)
        self.post.side_effect = [NotificationTransportError("timeout"), "accepted"]
        with self.assertLogs(pulse_notifications.logger, "WARNING"):
            self.assertEqual(pulse_notifications.drain(NOW)["retry"], 1)
        self.events.filter.return_value.update.assert_called_once_with(
            claimed_at=NOW + timedelta(minutes=2) - pulse_notifications.CLAIM_LEASE)
        self.assertEqual(pulse_notifications.drain(NOW + timedelta(minutes=3))["sent"], 1)
        self.assertEqual(self.post.call_args_list[0], self.post.call_args_list[1])
        self.assertEqual(self.post.call_args.args[0]["to"], ["founder@example.test"])

    def test_permanent_failure_and_expired_retry_window_finish_the_row(self):
        from content_factory.website_notification_transport import NotificationTransportError

        self.rows(1, 2)[1].created_at = NOW - pulse_notifications.RETRY_WINDOW
        self.post.side_effect = [NotificationTransportError("denied", retryable=False), NotificationTransportError("timeout")]
        with self.assertLogs(pulse_notifications.logger, "WARNING"):
            result = pulse_notifications.drain(NOW)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["retry"], 0)
        self.assertEqual(self.events.filter.return_value.update.call_count, 2)
        for update in self.events.filter.return_value.update.call_args_list:
            self.assertEqual(update.kwargs, {"processed_at": NOW})

    def test_repeated_sweeps_queue_one_dm_and_one_email_for_the_outcome(self):
        query = self.events.filter.return_value
        query.values_list.side_effect = [[], ["pulse-run:7:run-1:ready:dm", "pulse-run:7:run-1:ready:email"]]
        self.events.get_or_create.return_value = (None, True)
        with (
            patch.object(pulse_notifications.ContentFactoryRun, "objects") as runs,
            patch.object(pulse_notifications.PulseAgentRequest, "objects") as requests,
        ):
            runs.select_related.return_value.filter.return_value.order_by.return_value = [run("completed")]
            requests.filter.return_value.order_by.return_value = []
            self.assertEqual(pulse_notifications.enqueue(NOW)["created"], 2)
            self.assertEqual(pulse_notifications.enqueue(NOW)["created"], 0)
        self.assertEqual([call.kwargs["event_id"] for call in self.events.get_or_create.call_args_list],
                         ["pulse-run:7:run-1:ready:dm", "pulse-run:7:run-1:ready:email"])
        self.post.assert_not_called()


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
