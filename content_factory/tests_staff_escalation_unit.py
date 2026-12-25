"""The escalation ladder that staff read on each startup (plan F10). Nothing here sends."""
from datetime import timedelta

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import staff_escalation as escalation
from .founder_stuck_alerts import StuckCondition

CODE = "IMAGE_GENERATION_FAILED"


@override_settings(ARTICLES_STAFF_ESCALATION_LADDER_ENABLED=True)
class EscalationLadderTests(SimpleTestCase):
    def setUp(self):
        self.now = timezone.now()

    def condition(self, *, code=CODE, age=timedelta(hours=1)):
        return StuckCondition(organization_id=1, slot="run-1-stopped", kind="run_stopped", step="Writing an article", code=code,
                              stuck_since=self.now - age)

    def test_generic_or_internal_stop_alerts_at_once_then_the_owner_at_48_hours(self):
        state = escalation.ladder(now=self.now, stuck=[self.condition(code="UNCLASSIFIED")])
        self.assertEqual((state["kind"], state["rung"], state["next"]["id"]), ("generic_or_internal_stop", "staff_alert", "owner"))
        self.assertEqual(state["waitingOn"], "mlai")
        late = escalation.ladder(now=self.now, stuck=[self.condition(code="", age=timedelta(hours=49))])
        self.assertEqual((late["rung"], late["next"]), ("owner", None))

    def test_failed_run_reaches_staff_at_two_hours(self):
        early = escalation.ladder(now=self.now, stuck=[self.condition(age=timedelta(minutes=90))])
        late = escalation.ladder(now=self.now, stuck=[self.condition(age=timedelta(hours=3))])
        self.assertEqual((early["kind"], early["rung"], early["next"]["id"]), ("failed_run", None, "staff_alert"))
        self.assertEqual(late["rung"], "staff_alert")
        from .founder_stuck_alerts import RUN_STUCK_AFTER
        self.assertEqual(RUN_STUCK_AFTER, escalation.FAILED_RUN_AFTER)

    @override_settings(ARTICLES_STAFF_ESCALATION_LADDER_ENABLED=False)
    def test_shadow_ladder_shows_the_wait_the_sweep_really_uses(self):
        state = escalation.ladder(now=self.now, stuck=[self.condition(age=timedelta(hours=3))])
        rungs = {rung["id"]: rung for rung in state["rungs"]}
        self.assertFalse(rungs["staff_alert"]["reached"])  # six hours while the ladder is in shadow
        self.assertEqual(rungs["owner"]["sender"], "shadow_not_sent")

    def test_unanswered_ask_rides_the_e7_ladder(self):
        state = escalation.ladder(now=self.now, ask="describe_customer", ask_since=self.now - timedelta(hours=25))
        self.assertEqual((state["kind"], state["waitingOn"], state["rung"]), ("unanswered_ask", "founder", "founder_reminder_24h"))
        self.assertEqual({rung["sender"] for rung in state["rungs"]}, {"ask_ladder"})
        self.assertEqual(state["next"]["id"], "founder_reminder_72h")
        self.assertIsNone(escalation.ladder(now=self.now, ask="describe_customer", ask_since=None))

    def test_owner_escalation_is_once_within_the_horizon(self):
        due = escalation.owner_escalations([
            self.condition(age=timedelta(hours=47)), self.condition(age=timedelta(hours=50)),
            self.condition(age=timedelta(days=30))], now=self.now)
        self.assertEqual(len(due), 1)
        self.assertEqual((due[0].slot, due[0].details["escalation"]), ("run-1-stopped-owner", "owner"))

    def test_ask_since_reads_e7_notices(self):
        class Config:
            pillar_strategy = {"founder_notices": {"last": {
                "website:1": {"state": "your_turn", "ask": "authorize_github", "at": "2026-11-01T00:00:00+00:00"},
                "research:2": {"state": "your_turn", "ask": "choose_research_topic", "at": "2026-11-02T00:00:00+00:00"}}}}
        self.assertEqual(escalation.ask_since(Config, "authorize_github").isoformat(), "2026-11-01T00:00:00+00:00")
        self.assertIsNone(escalation.ask_since(Config, "agree_terms"))
