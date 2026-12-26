"""The always-on founder stuck alert and the staff console's stuck state, on synthetic rows."""
from datetime import timedelta
import re
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core.models import User
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun
from . import founder_stuck_alerts as stuck
from . import staff_console as console
from .models import OrganizationContentConfig

CHANNEL = "C0000000000"
SLACK = "integrations.services.slack.SlackService.get_client"
# A registered stop with no founder action, one that nothing automatic will fix, and one the founder fixes herself.
STRATEGY_CODE = "CONTENT_REVIEW_BUDGET_EXHAUSTED"
UNSUPPORTED_CODE = "IMAGE_GENERATION_FAILED"
FOUNDER_CODE = "GITHUB_ACCESS_REQUIRED"


def acknowledged(**kwargs):
    return {"ok": True, "ts": f"1700000000.{kwargs['client_msg_id'][:6]}"}


@override_settings(ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED=True, ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED=False,
                   ARTICLES_STAFF_ALERT_RULES_ENABLED=False, CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID=CHANNEL,
                   COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test")
class FounderStuckFixture(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        self.org = self.startup("Lavie Studio", "lavie.example.test", "Clara", "Founder")

    def startup(self, name, domain, first, last):
        user = User.objects.create_user(email=f"{uuid4().hex[:8]}@example.test", first_name=first, last_name=last)
        profile = VibeRaisingProfile.objects.create(user=user, role="founder")
        org = Organization.objects.create(domain=domain, name=name)
        VibeRaisingCompany.objects.create(profile=profile, organization=org, domain=domain, name=name)
        OrganizationContentConfig.objects.get_or_create(organization=org)
        return org

    def make_run(self, *, status="failed", workflow="article_generation", result=None, age=timedelta(hours=8), org=None, saved=True):
        org = org or self.org
        run = ContentFactoryRun.objects.create(run_id=f"run-{uuid4().hex[:12]}", workflow=workflow, domain=org.domain,
                                               organization=org, status=status, result=result or {},
                                               run_request={"saved_article": True} if saved else {})
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=self.now - age, updated_at=self.now - age)
        return run

    def sweep(self, now=None, side_effect=acknowledged):
        cache.delete(stuck.THROTTLE_KEY)
        with patch(SLACK) as client:
            client.return_value.chat_postMessage.side_effect = side_effect
            outcome = stuck.run_founder_stuck_alert_sweep(now=now or self.now)
        return outcome, [call.kwargs["text"] for call in client.return_value.chat_postMessage.call_args_list]

    def receipts(self, org=None):
        strategy = OrganizationContentConfig.objects.get(organization=org or self.org).pillar_strategy
        return [r for r in strategy.get("ops_alerts", {}).values() if r.get("alert_reason") == stuck.STUCK_REASON]


class FounderStuckAlertTests(FounderStuckFixture):
    def test_a_stopped_article_alerts_once_with_names_step_reason_duration_and_console_link(self):
        run = self.make_run(result={"error_code": STRATEGY_CODE}, age=timedelta(hours=27))
        outcome, texts = self.sweep()
        self.assertEqual((outcome["queued"], outcome["sent"]), (1, 1))
        text = texts[0]
        for expected in ("Founder stuck: Clara Founder at Lavie Studio (lavie.example.test).", "Step: Writing an article.",
                         f"Reason: {STRATEGY_CODE}: This is taking longer than usual.",
                         "Stuck for 1 day 3 hours.", f"Run {run.run_id}.",
                         f"Staff console: https://chat.example.test/admin/startups/{self.org.pk}"):
            self.assertIn(expected, text)
        self.assertEqual(self.receipts()[0]["state"], "sent")
        # Names are read at send time and never stored.
        self.assertNotIn("Clara", str(self.receipts()))
        # One alert per condition until it changes.
        self.assertEqual(self.sweep()[0]["queued"], 0)

    def test_condition_change_alerts_again(self):
        run = self.make_run()
        outcome, texts = self.sweep()
        self.assertEqual(outcome["queued"], 1)
        self.assertIn("Reason: The latest run stopped and the founder has nothing to press.", texts[0])
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="blocked")
        self.assertEqual(self.sweep()[0]["queued"], 1)
        self.assertEqual(len(self.receipts()), 2)

    @override_settings(ARTICLES_STAFF_ESCALATION_LADDER_ENABLED=True)
    def test_a_stop_still_waiting_after_48_hours_escalates_to_the_owner_once(self):
        # Plan 7.6 / F10: same channel and kill switch, one extra receipt, never for old history.
        self.make_run(age=timedelta(hours=50))
        outcome, texts = self.sweep()
        self.assertEqual(outcome["queued"], 2)
        self.assertEqual(sorted(r["details"].get("escalation", "") for r in self.receipts()), ["", "owner"])
        self.assertTrue(any(text.startswith("Escalated to the owner after 48 hours.") for text in texts))
        self.assertEqual(self.sweep(now=self.now + timedelta(minutes=11))[0]["queued"], 0)

    @override_settings(ARTICLES_STAFF_ESCALATION_LADDER_ENABLED=True)
    def test_a_failed_run_alerts_after_two_hours(self):
        self.make_run(result={"error_code": STRATEGY_CODE}, age=timedelta(hours=3))
        self.assertEqual(self.sweep()[0]["queued"], 1)

    @override_settings(ARTICLES_STAFF_ESCALATION_LADDER_ENABLED=True)
    def test_a_stop_nothing_automatic_will_fix_is_a_staff_task_within_minutes(self):
        # Plan F4: unsupported, generic or missing codes alert at five minutes.
        unsupported = self.make_run(result={"error_code": UNSUPPORTED_CODE}, age=timedelta(minutes=7))
        org2 = self.startup("Second", "second.example.test", "Sam", "Two")
        self.make_run(result={}, age=timedelta(minutes=8), org=org2)
        org3 = self.startup("Third", "third.example.test", "Kai", "Three")
        # A stop with a next approach still waits the usual two hours.
        self.make_run(result={"error_code": STRATEGY_CODE}, age=timedelta(minutes=30), org=org3)
        org4 = self.startup("Fourth", "fourth.example.test", "Lee", "Four")
        # Too fresh: a self-heal attempt or founder retry may still land.
        self.make_run(result={"error_code": UNSUPPORTED_CODE}, age=timedelta(minutes=2), org=org4)
        outcome, texts = self.sweep()
        self.assertEqual(outcome["queued"], 2)
        self.assertTrue(any(unsupported.run_id in text for text in texts))
        # Ageing into the usual window does not alert the same stops again: only the
        # strategy stop and the one that was too fresh alert now.
        self.assertEqual(self.sweep(now=self.now + timedelta(hours=3))[0]["queued"], 2)

    @override_settings(ARTICLES_STAFF_ESCALATION_LADDER_ENABLED=False)
    def test_the_five_minute_task_waits_for_the_ladder_switch(self):
        self.make_run(result={"error_code": UNSUPPORTED_CODE}, age=timedelta(minutes=7))
        self.assertEqual(self.sweep()[0]["queued"], 0)

    @override_settings(ARTICLES_STAFF_ESCALATION_LADDER_ENABLED=False)
    def test_the_ladder_is_shadow_until_switched_on(self):
        # Plan 7.5 rule 7: a new alert rule ships in shadow. The six-hour run wait
        # holds and the owner escalation is only counted.
        self.make_run(result={"error_code": STRATEGY_CODE}, age=timedelta(hours=3))
        waiting = self.startup("Second", "second.example.test", "Sam", "Two")
        self.make_run(age=timedelta(hours=50), org=waiting)
        outcome, _ = self.sweep()
        self.assertEqual((outcome["queued"], outcome["owner_escalations_shadow"]), (1, 1))
        self.assertEqual([r["details"].get("escalation") for r in self.receipts(waiting)], [None])
        self.assertEqual(self.receipts(), [])

    @override_settings(ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE="2026-09-29")
    def test_stops_from_before_the_other_alerts_begin_still_alert(self):
        run = self.make_run(result={"error_code": STRATEGY_CODE}, age=timedelta(days=60))
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=self.now - timedelta(days=400))
        self.assertEqual(self.sweep()[0]["queued"], 1)

    def test_what_the_older_website_setup_left_is_history(self):
        self.make_run(saved=False)
        for workflow in ("article_system_setup", "repo_scan"):
            self.make_run(workflow=workflow, org=self.startup(workflow, f"{workflow.replace('_', '-')}.example.test", "Sam", "Lee"))
        self.assertEqual(self.sweep()[0]["candidates"], 0)
        self.assertEqual(stuck.stuck_conditions_by_organization(Organization.objects.values_list("pk", flat=True), now=self.now), {})

    def test_a_failed_post_is_retried_after_its_condition_clears(self):
        run = self.make_run()
        outcome, _ = self.sweep(side_effect=RuntimeError("slack down"))
        self.assertEqual((outcome["queued"], outcome["undelivered"]), (1, 1))
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="completed")
        receipt = self.receipts()[0]
        self.assertEqual(receipt["state"], "pending")
        later = self.now + timedelta(minutes=10)
        outcome, texts = self.sweep(now=later)
        self.assertEqual((outcome["candidates"], outcome["sent"]), (0, 1))
        self.assertEqual(self.receipts()[0]["state"], "sent")
        # Nothing left waiting, so the next pass reads no receipts at all.
        self.assertEqual(cache.get(stuck.PENDING_ORGS_KEY), [])

    def test_runs_the_founder_can_act_on_or_that_moved_on_do_not_alert(self):
        self.make_run(result={"error_code": FOUNDER_CODE})                         # her turn, not stuck
        self.assertEqual(self.sweep()[0]["candidates"], 0)
        self.make_run(result={"failure": {"action": {"id": "buy_points"}}})        # named action
        self.assertEqual(self.sweep()[0]["candidates"], 0)
        self.make_run(result={"self_heal_v1": {"next_at": (self.now + timedelta(hours=1)).isoformat()}})
        self.assertEqual(self.sweep()[0]["candidates"], 0)
        self.make_run(result={"article_terminal_refund": {"settlement_reason": "not_written"}})     # paid back, and she can start anew
        self.assertEqual(self.sweep()[0]["candidates"], 0)
        self.make_run(result={"self_heal_v1": {"capped": True, "stop": {"code": STRATEGY_CODE}}})    # told as "self_heal_capped" already
        self.assertEqual(self.sweep()[0]["candidates"], 0)
        self.make_run(age=timedelta(hours=1))                                       # stopped, but recently
        self.assertEqual(self.sweep()[0]["candidates"], 0)
        older = self.make_run(age=timedelta(hours=30))
        self.make_run(status="running", age=timedelta(hours=7))                     # a newer run replaced it
        self.assertNotIn(older.run_id, str(stuck.find_stuck_conditions(now=self.now)))
        self.assertEqual(self.sweep()[0]["candidates"], 0)

    def test_kill_switch_does_no_queries(self):
        self.make_run()
        with override_settings(ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED=False), self.assertNumQueries(0):
            self.assertEqual(stuck.run_founder_stuck_alert_sweep(now=self.now), {"status": "disabled"})

    def test_runs_at_most_once_per_interval(self):
        self.make_run()
        self.assertEqual(self.sweep()[0]["status"], "completed")
        with self.assertNumQueries(0):
            self.assertEqual(stuck.run_founder_stuck_alert_sweep(now=self.now), {"status": "throttled"})

    def test_unconfigured_channel_still_records_and_logs(self):
        self.make_run()
        with override_settings(CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID=""):
            outcome, texts = self.sweep()
        self.assertEqual((outcome["unconfigured"], texts), (1, []))
        self.assertEqual(self.receipts()[0]["state"], "unconfigured")

    def test_names_cannot_inject_slack_markup(self):
        Organization.objects.filter(pk=self.org.pk).update(name="x")
        VibeRaisingCompany.objects.filter(organization=self.org).update(name="<!channel> Evil\nStartup")
        self.make_run()
        text = self.sweep()[1][0]
        self.assertIn("&lt;!channel&gt; Evil Startup", text)
        self.assertNotIn("<!channel>", text)


class FounderStuckBoundTests(FounderStuckFixture):
    """10 Nov 2026: an unbounded alert sweep OOM-killed the scheduler (#1325). This one must stay bounded."""

    def test_every_detection_query_is_limited_and_never_reads_whole_json_documents(self):
        for index in range(stuck.QUERY_LIMIT + 10):
            self.make_run(org=self.startup(f"Load {index}", f"load-{index}.example.test", "Load", str(index)),
                          result={"error_code": STRATEGY_CODE, "verification_summary": "x" * 1000})
        with CaptureQueriesContext(connection) as queries:
            conditions = stuck.find_stuck_conditions(now=self.now)
        # One scalar read of the marked test organisations (plan F1), then two
        # pages: the newest rows and the cursor's next page.
        self.assertEqual(len(queries), 3)
        marker = queries[0]["sql"]
        self.assertIn('"content_factory_org_config"."organization_id"', marker.split(" FROM ", 1)[0])
        self.assertNotIn('"pillar_strategy" FROM', marker)
        queries = queries[1:]
        self.assertEqual(len(conditions), stuck.QUERY_LIMIT + 10)
        for query in queries:
            sql = query["sql"]
            self.assertIn(f"LIMIT {stuck.QUERY_LIMIT}", sql)
            select = sql.split(" FROM ", 1)[0]
            # A whole JSON column is selected bare; single keys are read inside a JSON function call.
            for column in ('"content_factory_run"."result"', '"content_factory_run"."run_request"'):
                self.assertNotRegex(select, r"(?<!\()" + re.escape(column), column)
            self.assertNotIn("verification_summary", select)

    def test_one_sweep_queues_and_sends_a_bounded_number_of_alerts(self):
        for index in range(stuck.QUERY_LIMIT):
            self.make_run(org=self.startup(f"Load {index}", f"load-{index}.example.test", "Load", str(index)))
        with CaptureQueriesContext(connection) as queries:
            outcome, texts = self.sweep()
        self.assertEqual(outcome["queued"], stuck.MAX_ALERTS_PER_SWEEP)
        self.assertLessEqual(len(texts), stuck.MAX_ALERTS_PER_SWEEP)
        # Fixed work per alert; nothing grows with the number of startups or receipts.
        # (One of the 17 is the queue's test-organisation check, plan F1.)
        self.assertLessEqual(len(queries), 17 * stuck.MAX_ALERTS_PER_SWEEP)

    def test_already_alerted_rows_never_hide_a_new_stuck_founder(self):
        # 60 newer stops are already alerted; one older stop is new. A plain
        # newest-50 window would never read it.
        for index in range(stuck.QUERY_LIMIT + 10):
            self.make_run(org=self.startup(f"Load {index}", f"load-{index}.example.test", "Load", str(index)),
                          age=timedelta(hours=7, minutes=index))
        for _ in range(3):
            self.sweep()
        self.assertEqual(sum(len(self.receipts(org)) for org in Organization.objects.exclude(pk=self.org.pk)),
                         stuck.QUERY_LIMIT + 10)
        older = self.startup("Older", "older.example.test", "Older", "Founder")
        # Past the owner-escalation horizon (plan F10), so it holds one receipt.
        self.make_run(org=older, age=timedelta(days=20))
        middle = self.startup("Middle", "middle.example.test", "Middle", "Founder")
        self.make_run(org=middle, age=timedelta(hours=7, minutes=55))
        for _ in range(3):
            self.sweep()
        self.assertEqual(len(self.receipts(older)), 1)
        self.assertEqual(len(self.receipts(middle)), 1)


@override_settings(MY_STARTUP_STAFF_CONSOLE_ENABLED=True)
class StaffConsoleStuckStateTests(FounderStuckFixture):
    def test_a_stopped_run_reads_as_stuck_not_working(self):
        self.make_run(result={"error_code": STRATEGY_CODE}, age=timedelta(minutes=5))
        row = console.startup_detail(self.org.pk, now=self.now)
        self.assertEqual(row["state"], "stuck")
        self.assertEqual(row["stuckReason"]["code"], STRATEGY_CODE)
        self.assertEqual(row["stuckReason"]["stepLabel"], "Writing an article")
        self.assertTrue(row["stuckReason"]["description"])

    def test_the_list_shows_who_is_stuck_and_for_how_long(self):
        self.make_run(result={"error_code": STRATEGY_CODE}, age=timedelta(days=2))
        self.make_run(status="running", org=self.startup("Busy", "busy.example.test", "Sam", "Lee"))
        page = console.startup_list({"state": "stuck"}, now=self.now)
        self.assertEqual([r["organizationId"] for r in page["results"]], [self.org.pk])
        row = page["results"][0]
        self.assertEqual((row["stuckReason"]["step"], row["stuckReason"]["kind"]), ("article_generation", "run_stopped"))
        self.assertGreaterEqual(row["stuckReason"]["stuckMinutes"], 48 * 60)
        self.assertEqual(len(console.startup_detail(self.org.pk, now=self.now)["stuckReasons"]), 1)

    def test_founder_with_an_ask_stays_your_turn(self):
        self.make_run(result={"error_code": FOUNDER_CODE}, age=timedelta(minutes=5))
        row = console.startup_detail(self.org.pk, now=self.now)
        self.assertEqual(row["state"], "your_turn")
        self.assertIsNone(row["stuckReason"])

    def test_a_legacy_only_founder_code_is_your_turn_in_the_console_and_never_alerts(self):
        from copy import deepcopy
        from .website_failure_contract import load_registry
        registry = deepcopy(load_registry())
        action = registry["by_code_v2"][FOUNDER_CODE]["action_id"]
        registry["by_code"]["LEGACY_ONLY_FOUNDER_STOP"] = {"failure_class": "needs_user", "action_id": action}
        with patch("content_factory.website_failure_contract.load_registry", return_value=registry), \
                patch("content_factory.registry_policy.load_registry", return_value=registry):
            self.make_run(result={"error_code": "LEGACY_ONLY_FOUNDER_STOP"})
            self.assertEqual(console.startup_detail(self.org.pk, now=self.now)["state"], "your_turn")
            self.assertEqual(self.sweep()[0]["candidates"], 0)
