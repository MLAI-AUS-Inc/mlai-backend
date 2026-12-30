"""B10: no generic stop reaches a founder, with the switch on or off.

A terminal run whose code is missing, generic or unregistered is ours to fix,
and staff are alerted when it arrives.
"""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from . import founder_journey, no_generic_stop, registry_policy
from .tests_founder_journey_unit import JourneyFixture, make_run


class GenericStopRuleTests(SimpleTestCase):
    def test_switch_decides_the_code_a_codeless_terminal_is_stored_under(self):
        with override_settings(ARTICLES_NO_GENERIC_STOP_ENABLED=True):
            self.assertEqual(no_generic_stop.uncoded_failure_code(), "TERMINAL_CODE_MISSING")
        with override_settings(ARTICLES_NO_GENERIC_STOP_ENABLED=False):
            self.assertEqual(no_generic_stop.uncoded_failure_code(), "UNCLASSIFIED")

    def test_generic_codes_are_ours_to_fix(self):
        for code in (None, "", "UNCLASSIFIED", "INTERNAL_ERROR", "TERMINAL_CODE_MISSING", "unclassified"):
            self.assertEqual(no_generic_stop.generic_stop_reason(code), "codeless_terminal", code)
        self.assertEqual(no_generic_stop.generic_stop_reason("NOT_A_REGISTERED_CODE_XYZ"), "unregistered_failure_code")

    def test_registered_codes_with_an_owner_or_founder_action_are_not_generic(self):
        for code in ("github_access_required", "website_not_connected", "EDITORIAL_REJECTED", "sdk_controller_conflict"):
            self.assertIsNone(no_generic_stop.generic_stop_reason(code), code)

    def test_every_needs_user_code_names_an_action(self):
        registry = registry_policy.load_registry()["by_code_v2"]
        silent = [code for code, entry in registry.items()
                  if entry["failure_class"] == "needs_user" and no_generic_stop.generic_stop_reason(code)]
        self.assertEqual(silent, [])


def _run(status="cancelled", *, result=None, error=""):
    return SimpleNamespace(status=status, result=result if result is not None else {}, error=error)


class OwnerInitiatedStopTests(SimpleTestCase):
    """Who stopped a run, read from its own record; no database."""

    def test_what_the_owner_stopped_is_not_ours_to_fix(self):
        for result in ({"cancellation_reason": "owner_cancelled"}, {"cancellation_reason": "draft_deleted"},
                       {"cancellation_reason": "unspecified", "cancelled_by": "owner"}, {}):
            with self.subTest(result=result):
                self.assertTrue(founder_journey.is_owner_initiated_stop(_run(result=result)))

    def test_staff_failures_and_system_stops_stay_ours(self):
        for run in (_run(result={"cancellation_reason": "system_stop", "cancelled_by": "staff"}),
                    _run(result={"cancellation_reason": "worker_heartbeat_lost", "cancelled_by": "system"}),
                    _run(error="Worker stopped."), _run("failed", result={"cancelled_by": "owner"})):
            with self.subTest(run=run):
                self.assertFalse(founder_journey.is_owner_initiated_stop(run))


class P2CopyGenericStopTests(JourneyFixture, TestCase):
    def test_copy_id_for_answers_fixing_for_a_generic_terminal_in_the_cohort(self):
        with patch.object(registry_policy, "_policy_v2_for", return_value=True):
            self.assertEqual(registry_policy.copy_id_for(None, organization=self.org, terminal=True, self_heal=None),
                             "fixing")
            self.assertEqual(registry_policy.copy_id_for("UNCLASSIFIED", organization=self.org, terminal=True,
                                                         self_heal=None), "fixing")
            self.assertEqual(registry_policy.copy_id_for("EDITORIAL_REJECTED", organization=self.org, terminal=True,
                                                         self_heal=None), "stopped")
            with override_settings(ARTICLES_NO_GENERIC_STOP_ENABLED=False):
                self.assertEqual(registry_policy.copy_id_for(None, organization=self.org, terminal=True,
                                                             self_heal=None), "stopped")


class GenericStopAlertTests(JourneyFixture, TestCase):
    def test_a_generic_stop_alerts_staff_once_and_an_owner_cancel_does_not(self):
        run = make_run(self.org, status="failed", result={"error_code": "TERMINAL_CODE_MISSING"})
        with patch("content_factory.founder_journey_alerts.queue_founder_journey_alert", return_value="alert") as queue:
            self.assertEqual(no_generic_stop.alert_generic_stop(run), "alert")
            queue.assert_called_once_with(organization=self.org, alert_reason="codeless_terminal", run=run)
            owner = make_run(self.org, status="cancelled", result={"cancellation_reason": "owner_cancelled"})
            self.assertIsNone(no_generic_stop.alert_generic_stop(owner))
            registered = make_run(self.org, status="failed", result={"error_code": "EDITORIAL_REJECTED"})
            self.assertIsNone(no_generic_stop.alert_generic_stop(registered))
            self.assertEqual(queue.call_count, 1)

    def test_an_unregistered_code_alerts_with_its_own_reason(self):
        run = make_run(self.org, status="failed", result={"error_code": "NOT_A_REGISTERED_CODE_XYZ"})
        with patch("content_factory.founder_journey_alerts.queue_founder_journey_alert", return_value="alert") as queue:
            no_generic_stop.alert_generic_stop(run)
        self.assertEqual(queue.call_args.kwargs["alert_reason"], "unregistered_failure_code")

    @override_settings(ARTICLES_NO_GENERIC_STOP_ENABLED=False)
    def test_switch_off_sends_no_immediate_alert(self):
        run = make_run(self.org, status="failed", result={})
        with patch("content_factory.founder_journey_alerts.queue_founder_journey_alert") as queue:
            self.assertIsNone(no_generic_stop.alert_generic_stop(run))
        queue.assert_not_called()
