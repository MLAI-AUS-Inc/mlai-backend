"""Monthly update stops: who fixes them, what staff see, and when the queue waits.

No database: runs are plain objects.
"""
from datetime import timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils import timezone

from content_factory import staff_alert_rules
from content_factory.founder_journey_alerts import is_monthly_not_incident
from startup_updates import failure_kinds as fk

NO_FACTS_TEXT = ("Your connections were checked, but no usable facts were found for this period. "
                 "Add notes or a document, then try again.")


def run(status="failed", *, failure=None, error="", workflow=fk.STARTUP_UPDATE_WORKFLOW):
    now = timezone.now()
    result = {"failure": failure} if failure is not None else {}
    return SimpleNamespace(workflow=workflow, status=status, result=result, error=error, run_request={},
                           created_at=now - timedelta(minutes=1), updated_at=now)


class KindTests(SimpleTestCase):
    def test_reported_kind_wins(self):
        self.assertEqual(fk.failure_kind(run(failure={"kind": fk.PROVIDER_QUOTA})), fk.PROVIDER_QUOTA)

    def test_older_runs_are_read_from_their_sentence(self):
        self.assertEqual(fk.failure_kind(run(error=NO_FACTS_TEXT)), fk.NO_FACTS)
        self.assertEqual(fk.failure_kind(run(error="MLAI could not read any of your tools for this month.")),
                         fk.NOTHING_TO_READ)
        self.assertEqual(fk.failure_kind(run(error="pulse_context_limit: 400k tokens")), fk.INPUT_TOO_LARGE)

    def test_older_codes_are_mapped(self):
        self.assertEqual(fk.failure_kind(run(failure={"code": "LLM_INVALID_STRUCTURED_OUTPUT"})),
                         fk.MODEL_OUTPUT_INVALID)

    def test_unknown_stop_is_internal(self):
        self.assertEqual(fk.failure_kind(run(error="Traceback ...")), fk.INTERNAL)
        self.assertEqual(fk.failure_kind(run(failure={"kind": "made_up"})), fk.INTERNAL)

    def test_only_stopped_monthly_runs_have_a_kind(self):
        self.assertIsNone(fk.failure_kind(run("completed", error=NO_FACTS_TEXT)))
        self.assertIsNone(fk.failure_kind(run("running")))
        self.assertIsNone(fk.failure_kind(run(error=NO_FACTS_TEXT, workflow="founder_article")))

    def test_alert_code_and_founder_message(self):
        self.assertEqual(fk.alert_code(run(failure={"kind": fk.WORKER_LOST})), "PULSE_WORKER_LOST")
        self.assertTrue(fk.founder_message(run(error=NO_FACTS_TEXT)))
        self.assertIsNone(fk.founder_message(run(failure={"kind": fk.INTERNAL})))

    def test_kind_list_matches_valley(self):
        self.assertEqual(fk.KINDS, fk.FOUNDER_KINDS | fk.STAFF_KINDS)
        self.assertFalse(fk.FOUNDER_KINDS & fk.STAFF_KINDS)


class QueuePauseTests(SimpleTestCase):
    def test_an_empty_month_does_not_hold_the_next_month(self):
        self.assertFalse(fk.pauses_queue(fk.NO_FACTS))
        self.assertFalse(fk.pauses_queue(fk.INPUT_TOO_LARGE))

    def test_a_stop_that_would_repeat_holds_the_queue(self):
        for kind in (fk.NOTHING_TO_READ, fk.SOURCES_NEED_ATTENTION, fk.PROVIDER_QUOTA, fk.INTERNAL):
            self.assertTrue(fk.pauses_queue(kind), kind)
        self.assertFalse(fk.pauses_queue(None))


class AlertTests(SimpleTestCase):
    def test_founder_stop_is_not_an_incident(self):
        self.assertTrue(is_monthly_not_incident(run(error=NO_FACTS_TEXT)))
        self.assertTrue(is_monthly_not_incident(run(failure={"kind": fk.SOURCES_NEED_ATTENTION})))
        self.assertFalse(is_monthly_not_incident(run(failure={"kind": fk.PROVIDER_QUOTA})))

    def test_monthly_runs_never_alert_as_codeless(self):
        reasons = staff_alert_rules._run_reasons(run(error=NO_FACTS_TEXT), timezone.now())
        self.assertNotIn("codeless_terminal", reasons)
        self.assertNotIn("unregistered_failure_code", reasons)

    def test_a_monthly_run_cancelled_by_something_else_still_alerts(self):
        reasons = staff_alert_rules._run_reasons(run("cancelled", error="Interrupted."), timezone.now())
        self.assertIn("codeless_terminal", reasons)

    def test_article_runs_still_alert_as_codeless(self):
        reasons = staff_alert_rules._run_reasons(run(workflow="founder_article"), timezone.now())
        self.assertIn("codeless_terminal", reasons)
