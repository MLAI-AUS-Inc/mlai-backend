"""A setup that stopped on a failure of ours is re-opened once, not handed to the founder."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from . import website_setup_doctor as doctor, website_setup_doctor_repairs as repairs
from .founder_journey_testing import _connect, make_history_free_org
from .website_models import WebsiteConnectionOperation

ON = {"ARTICLES_SETUP_DOCTOR_REPAIRS_ENABLED": True}


class Fixture(TestCase):
    def setUp(self):
        cache.clear()
        self.built = make_history_free_org()
        self.org, self.config = self.built.organization, self.built.config
        self.connection, _ = _connect(self.org, self.config, repo="example-doctor/website")
        self.connection.authorized_by = self.built.owner
        self.connection.save(update_fields=["authorized_by"])
        self.config.refresh_from_db()
        self.enterContext(patch("content_factory.website_prepare.advance_prepare",
                                side_effect=AssertionError("no prepare step in tests")))

    def stopped(self, *, failure_class="repairable", code="article_surface_unresolved", action="retry", receipt=None):
        op = WebsiteConnectionOperation.objects.create(
            connection=self.connection, generation=self.connection.generation, action="prepare", state="needs_attention",
            idempotency_key=f"{self.connection.pk}:prepare:{self.connection.generation}",
            payload={"company_id": str(self.built.company.pk), "attempt": 1, "user_clicks": 1,
                     "requested_by_user_id": str(self.built.owner.pk)},
            receipt={"status": "needs_attention", "reason_code": code, "failure_class": failure_class, "current_step": "setup",
                     "scan_run_id": "scan-1", "setup_run_id": "setup-1", "completed_steps": ["verify-access", "scan"],
                     "user_action": {"id": action, "label": "Try again"}, **(receipt or {})})
        WebsiteConnectionOperation.objects.filter(pk=op.pk).update(updated_at=op.updated_at - timedelta(days=9))
        return op

    def newest(self):
        return self.connection.operations.filter(action="prepare").order_by("-created_at", "-pk").first()


class RepairSweepTests(Fixture):
    def test_off_by_default_changes_nothing(self):
        op = self.stopped()
        self.assertEqual(repairs.run_setup_doctor_repair_sweep(), {"status": "disabled"})
        op.refresh_from_db()
        self.assertEqual(op.state, "needs_attention")

    @override_settings(**ON)
    def test_a_handed_back_stop_is_reopened_once_from_a_fresh_scan(self):
        # Production, 11 Dec 2026: Examon sat 43 days behind "retry" on article_surface_unresolved.
        op = self.stopped()
        self.assertEqual(doctor.diagnose(doctor.collect(self.connection))["cause"], "setup_approach_failed")
        self.assertEqual(repairs.run_setup_doctor_repair_sweep(), {"status": "ran", "applied": 1, "refused": 0, "skipped": 0})
        reopened = self.newest()
        self.assertEqual((reopened.state, reopened.receipt["current_step"]), ("pending", "scan"))
        self.assertEqual(reopened.payload["requested_by_user_id"], str(self.built.owner.pk))
        row = reopened.receipt[repairs.RECEIPT_KEY][-1]
        self.assertEqual((row["repair"], row["outcome"], row["stop"]),
                         ("next_approach", "applied", "setup_approach_failed:article_surface_unresolved"))
        self.assertEqual(repairs.run_setup_doctor_repair_sweep(), {"status": "throttled"})

    @override_settings(**ON)
    def test_the_same_stop_is_not_repaired_twice_and_two_repairs_hand_it_to_staff(self):
        self.stopped()
        repairs.run_setup_doctor_repair_sweep()
        reopened = self.newest()

        def stop_again(code):
            WebsiteConnectionOperation.objects.filter(pk=reopened.pk).update(state="needs_attention", receipt={
                **reopened.receipt, "status": "needs_attention", "reason_code": code, "failure_class": "repairable",
                "user_action": {"id": "open_run"}}, updated_at=reopened.updated_at - timedelta(days=1))
            cache.clear()

        stop_again("article_surface_unresolved")
        self.assertEqual(repairs.run_setup_doctor_repair_sweep()["skipped"], 1)
        stop_again("DIRECTORY_DEPENDENCY_VALIDATION_FAILED")
        self.assertEqual(repairs.run_setup_doctor_repair_sweep()["applied"], 1)
        reopened = self.newest()
        stop_again("UNCLASSIFIED")
        verdict = doctor.diagnose(doctor.collect(self.connection))
        self.assertEqual((verdict["cause"], verdict["owner"]), ("repairs_exhausted", "staff"))
        self.assertEqual(repairs.run_setup_doctor_repair_sweep(), {"status": "ran", "applied": 0, "refused": 0, "skipped": 0})

    @override_settings(**ON)
    def test_a_founders_turn_and_a_fresh_stop_are_left_alone(self):
        op = self.stopped(failure_class="unsupported", action="choose_article_channel")
        self.assertEqual(repairs.run_setup_doctor_repair_sweep()["applied"], 0)
        WebsiteConnectionOperation.objects.filter(pk=op.pk).delete()
        cache.clear()
        fresh = self.stopped()
        WebsiteConnectionOperation.objects.filter(pk=fresh.pk).update(updated_at=fresh.created_at)
        self.assertEqual(repairs.run_setup_doctor_repair_sweep(), {"status": "ran", "applied": 0, "refused": 0, "skipped": 0})

    @override_settings(**ON)
    def test_a_held_setup_cap_refuses_the_repair(self):
        from . import website_prepare_setup_cap as setup_cap
        op = self.stopped(receipt={setup_cap.HELD_KEY: {"at": "2026-12-01T00:00:00+00:00"}})
        self.assertEqual(repairs.run_setup_doctor_repair_sweep(), {"status": "ran", "applied": 0, "refused": 1, "skipped": 0})
        op.refresh_from_db()
        self.assertEqual(op.state, "needs_attention")
        self.assertNotIn(repairs.RECEIPT_KEY, op.receipt)


class FounderViewTests(Fixture):
    def test_without_the_switch_the_founder_still_gets_try_again(self):
        from .website_operations import prepare_receipt
        shown = prepare_receipt(self.stopped())
        self.assertEqual(shown["user_action"]["id"], "retry")
        self.assertNotIn("doctor_repair", shown)

    @override_settings(**ON)
    def test_a_queued_stop_shows_nothing_to_press_and_is_never_called_unsupported(self):
        from .website_operations import prepare_receipt
        op = self.stopped(failure_class="strategy", code="ARTICLE_DIRECTORY_AGENT_BUDGET", action="open_run",
                          receipt={"failure": {"schema_version": 1, "code": "ARTICLE_DIRECTORY_AGENT_BUDGET", "failure_class": "strategy",
                                               "retryable": True, "user_message": "Setup ran out of budget."}})
        shown = prepare_receipt(op)
        self.assertEqual((shown["owner_can_retry"], shown["retryable"], shown["failure_class"], shown["doctor_repair"]),
                         (False, False, "repairable", "queued"))
        self.assertNotIn("user_action", shown)
        self.assertEqual((shown["failure"]["failure_class"], shown["failure"]["retryable"]), ("repairable", False))
        self.assertEqual(shown["message"], repairs.FOUNDER_MESSAGE)
        op.refresh_from_db()
        self.assertEqual(op.receipt["failure"]["failure_class"], "strategy")  # the saved receipt is untouched

    @override_settings(**ON)
    def test_a_founders_own_action_and_a_held_cap_keep_their_wording(self):
        from . import website_prepare_setup_cap as setup_cap
        from .website_operations import prepare_receipt
        self.assertNotIn("doctor_repair", prepare_receipt(self.stopped(action="authorize_github")))
        WebsiteConnectionOperation.objects.all().delete()
        self.assertNotIn("doctor_repair", prepare_receipt(self.stopped(receipt={setup_cap.HELD_KEY: {"at": "x"}})))


class RepairPacingTests(Fixture):
    """Production, 11 Dec 2026: five restarts in ten minutes crowded Content Factory and all failed on capacity."""

    @override_settings(**ON)
    def test_no_second_restart_while_the_last_one_is_still_working_or_too_recent(self):
        self.stopped()
        self.assertEqual(repairs.run_setup_doctor_repair_sweep()["applied"], 1)
        cache.delete(repairs.THROTTLE_KEY)
        with patch.object(doctor, "report", side_effect=AssertionError("paced: no second pass")):
            self.assertEqual(repairs.run_setup_doctor_repair_sweep()["status"], "paced")
            # The spacing has passed, but the re-opened preparation is still working.
            cache.delete(repairs.THROTTLE_KEY)
            cache.delete(repairs.LAST_APPLIED_KEY)
            self.assertEqual(repairs.run_setup_doctor_repair_sweep()["status"], "paced")

    @override_settings(**ON)
    def test_the_next_restart_goes_ahead_once_the_last_one_has_stopped(self):
        self.stopped()
        self.assertEqual(repairs.run_setup_doctor_repair_sweep()["applied"], 1)
        reopened = self.newest()
        WebsiteConnectionOperation.objects.filter(pk=reopened.pk).update(state="needs_attention")
        cache.delete(repairs.THROTTLE_KEY)
        cache.delete(repairs.LAST_APPLIED_KEY)
        self.assertEqual(repairs.run_setup_doctor_repair_sweep()["status"], "ran")

    @override_settings(**ON)
    def test_a_restarted_preparation_is_not_reported_as_stuck_since_it_was_created(self):
        from django.utils import timezone
        from . import founder_stuck_alerts as stuck

        op = self.stopped()
        WebsiteConnectionOperation.objects.filter(pk=op.pk).update(created_at=timezone.now() - timedelta(days=43), attempts=42)
        self.assertEqual(repairs.run_setup_doctor_repair_sweep()["applied"], 1)
        reopened = self.newest()
        WebsiteConnectionOperation.objects.filter(pk=reopened.pk).update(created_at=timezone.now() - timedelta(days=43), attempts=42)
        now = timezone.now()
        kinds = [c.kind for c in stuck.stuck_conditions_by_organization([self.org.pk], now=now).get(self.org.pk, [])]
        self.assertNotIn("operation_retrying", kinds)
        # Still working two days on: now it is stuck, measured from the restart.
        later = now + stuck.OPERATION_PENDING_AFTER + timedelta(hours=1)
        found = [c for c in stuck.stuck_conditions_by_organization([self.org.pk], now=later).get(self.org.pk, [])
                 if c.kind == "operation_retrying"]
        self.assertEqual(len(found), 1)
        self.assertLess(later - found[0].stuck_since, timedelta(days=3))


class QuietAfterAFailedRunTests(Fixture):
    def test_late_updates_for_an_ended_run_are_not_an_incident(self):
        from types import SimpleNamespace
        from .reconciliation import _late_updates_after_the_run_ended as late

        refused = [{"code": "website_operation_terminal"}] * 4
        self.assertTrue(late(SimpleNamespace(status="failed"), refused))
        self.assertFalse(late(SimpleNamespace(status="running"), refused))
        self.assertFalse(late(SimpleNamespace(status="failed"), [*refused, {"code": "website_generation_changed"}]))
        self.assertFalse(late(SimpleNamespace(status="failed"), []))

    def test_all_set_is_only_said_when_the_website_is_ready(self):
        from .service_views import _website_setup_unfinished as unfinished
        from .website_models import WebsiteReadiness

        domain = self.org.domain
        self.assertFalse(unfinished(""))
        WebsiteReadiness.objects.update_or_create(connection=self.connection, defaults={
            "generation": self.connection.generation, "state": "not_set_up"})
        self.assertTrue(unfinished(domain))
        WebsiteReadiness.objects.filter(connection=self.connection).update(state="ready")
        self.assertFalse(unfinished(domain))
