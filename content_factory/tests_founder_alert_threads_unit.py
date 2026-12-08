"""Plan F7: one Slack thread per founder problem, the codeless rule, and the 9 am summary.

No database: receipts and runs are plain dicts and objects.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from content_factory import founder_journey_alerts as alerts
from content_factory import staff_alert_rules
from content_factory import founder_alert_summary
from content_factory.founder_alert_summary import open_problems, summary_text

NOW = datetime(2026, 12, 7, 22, 0, tzinfo=dt_timezone.utc)  # 9 am Melbourne, 8 Dec
CHANNEL = "C0123456789"


def sent(alert_id, *, product, hours_ago, thread_ts=None, reason="run_terminal", **extra):
    return {"alert_id": alert_id, "alert_reason": reason, "state": "sent", "channel_id": CHANNEL,
            "message_id": f"17000.{alert_id}", "sent_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
            "product": product, **({"thread_ts": thread_ts} if thread_ts else {}), **extra}


class ProductTests(SimpleTestCase):
    def test_products(self):
        self.assertEqual(alerts.incident_product({"alert_reason": "run_terminal"}, "startup_monthly_update"),
                         "monthly_update")
        self.assertEqual(alerts.incident_product({"alert_reason": "run_terminal"}, "article_system_setup"), "website")
        self.assertEqual(alerts.incident_product({"alert_reason": "connection_invariant"}), "website")
        self.assertEqual(alerts.incident_product({"alert_reason": "founder_stuck", "details": {"item": "website"}}),
                         "website")
        self.assertEqual(alerts.incident_product({"alert_reason": "ask_waiting", "details": {"ask": "approve_setup"}}),
                         "website")
        self.assertEqual(alerts.incident_product({"alert_reason": "run_terminal"}, "article_generation"), "articles")
        self.assertEqual(alerts.incident_product({"alert_reason": "no_draft_24h"}), "articles")
        self.assertEqual(alerts.incident_product({"alert_reason": "free_cap_spike"}), "startup")


class ProblemThreadTests(SimpleTestCase):
    def container(self, *receipts):
        return {alerts.RECEIPTS_KEY: {receipt["alert_id"]: receipt for receipt in receipts}}

    def test_a_new_alert_on_an_open_problem_replies_in_its_thread(self):
        parent = sent("a", product="monthly_update", hours_ago=3)
        thread = alerts._problem_thread({"alert_id": "b"}, self.container(parent), CHANNEL, "monthly_update", NOW)
        self.assertEqual(thread, parent["message_id"])

    def test_another_product_a_cleared_or_old_problem_starts_a_new_post(self):
        for parent in (sent("a", product="website", hours_ago=3),
                       sent("a", product="monthly_update", hours_ago=3, resolved_at=NOW.isoformat()),
                       sent("a", product="monthly_update", hours_ago=24 * 8)):
            with self.subTest(parent=parent):
                self.assertEqual(alerts._problem_thread({"alert_id": "b"}, self.container(parent), CHANNEL,
                                                        "monthly_update", NOW), "")

    def test_a_reply_never_becomes_a_thread(self):
        reply = sent("a", product="articles", hours_ago=1, thread_ts="1699.x")
        self.assertEqual(alerts._problem_thread({"alert_id": "b"}, self.container(reply), CHANNEL, "articles", NOW), "")


class CodelessRuleTests(SimpleTestCase):
    def run_with(self, code):
        result = {"failure": {"code": code}} if code else {}
        return SimpleNamespace(workflow="article_generation", status="failed", result=result, run_request={},
                               error="", created_at=NOW, updated_at=NOW)

    def test_codeless_means_no_code_or_a_generic_one(self):
        for code in ("", "UNCLASSIFIED", "INTERNAL_ERROR"):
            with self.subTest(code=code):
                self.assertIn("codeless_terminal", staff_alert_rules._run_reasons(self.run_with(code), NOW))

    def test_a_specific_code_is_not_codeless(self):
        self.assertNotIn("codeless_terminal",
                         staff_alert_rules._run_reasons(self.run_with("CONTENT_REVIEW_BUDGET_EXHAUSTED"), NOW))

    def test_slack_text_uses_the_stored_code(self):
        context = {"org_id": 1, "domain": "x.test", "company_id": "", "run_id": "r", "workflow": "article_generation",
                   "run_status": "failed", "stop_code": "UNCLASSIFIED", "lead_code": "", "step_attempts": None,
                   "staff_link": ""}
        self.assertIn("(codeless_terminal)", alerts.alert_text({"alert_reason": "codeless_terminal"}, context))
        context["stop_code"] = "CONTENT_REVIEW_BUDGET_EXHAUSTED"
        self.assertIn("(run_terminal)", alerts.alert_text({"alert_reason": "codeless_terminal"}, context))


class SummaryTests(SimpleTestCase):
    def test_one_line_per_open_problem_with_owner_and_updates(self):
        parent = sent("a", product="monthly_update", hours_ago=60)
        reply = sent("b", product="monthly_update", hours_ago=2, thread_ts=parent["message_id"])
        waiting = sent("c", product="website", hours_ago=5, reason="ask_waiting")
        cleared = sent("d", product="articles", hours_ago=5, resolved_at=NOW.isoformat())
        index = [(173, {r["alert_id"]: r for r in (parent, reply)}), (30, {r["alert_id"]: r for r in (waiting, cleared)})]
        problems = open_problems(index, now=NOW)
        self.assertEqual([(p["organization_id"], p["product"]) for p in problems],
                         [(173, "monthly_update"), (30, "website")])
        text = summary_text(problems, {173: "la-vie.com.au", 30: "talathrive.com"}, now=NOW)
        self.assertIn("2 open across 2 startups, 1 new since yesterday, 1 waiting on MLAI", text)
        self.assertIn("la-vie.com.au: Monthly update, open 2 days, waiting on MLAI (run_terminal). 1 update today.", text)
        self.assertIn("talathrive.com: Website, open 5 h, waiting on founder (ask_waiting).", text)

    def test_one_line_per_startup_and_product_with_alert_count(self):
        # Alerts sent before problem threads have no product key: it is derived.
        old = [sent(f"o{i}", product=None, hours_ago=100 - i, reason="codeless_terminal",
                    details={"workflow": "startup_monthly_update"}) for i in range(3)]
        for receipt in old:
            receipt.pop("product")
        latest = sent("n", product="monthly_update", hours_ago=1, reason="no_draft_24h")
        site = sent("w", product="website", hours_ago=2, reason="ask_waiting")
        index = [(16, {r["alert_id"]: r for r in (*old, latest, site)})]
        text = summary_text(open_problems(index, now=NOW), {16: "mlai.au"}, now=NOW)
        self.assertIn("2 open across 1 startups", text)
        self.assertEqual(text.count("mlai.au"), 2, text)
        self.assertIn("mlai.au: Monthly update, open 4 days, waiting on MLAI (no_draft_24h, 4 alerts).", text)
        self.assertNotIn("Startup", text)

    def test_run_workflow_names_the_product_of_an_old_receipt(self):
        old = sent("p", product=None, hours_ago=30, reason="codeless_terminal", run_pk=6041)
        old.pop("product")
        problems = open_problems([(173, {"p": old})], now=NOW, workflows={6041: "startup_monthly_update"})
        self.assertEqual(problems[0]["product"], "monthly_update")

    def test_no_draft_is_the_founders_turn_while_they_have_a_step(self):
        from content_factory.founder_alert_summary import with_founder_steps
        index = [(40, {"a": sent("a", product="articles", hours_ago=30, reason="no_draft_24h")}),
                 (41, {"b": sent("b", product="articles", hours_ago=30, reason="no_draft_24h")})]
        problems = with_founder_steps(open_problems(index, now=NOW),
                                      step=lambda org: "Connect your website" if org == 40 else None)
        text = summary_text(problems, {40: "a.com", 41: "b.com"}, now=NOW)
        self.assertIn("2 open across 2 startups, 0 new since yesterday, 1 waiting on MLAI", text)
        self.assertIn("a.com: Articles, open 30 h, waiting on founder to connect your website (no_draft_24h).", text)
        self.assertIn("b.com: Articles, open 30 h, waiting on MLAI (no_draft_24h).", text)

    def test_nothing_open(self):
        self.assertIn("nothing open", summary_text([], {}, now=NOW))


@override_settings(ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED=True, ARTICLES_FOUNDER_ALERT_SUMMARY_ENABLED=True,
                   ARTICLES_FOUNDER_ALERT_THREADS_ENABLED=True, CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID=CHANNEL)
class SummaryPostTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.posts = []
        patches = [
            mock.patch.object(alerts, "_receipt_index", return_value=[]),
            mock.patch.object(alerts, "_post", side_effect=lambda channel, text, key: (self.posts.append(text) or (True, "1.0"))),
            mock.patch("content_factory.founder_test_orgs.test_organization_ids", return_value=set()),
            mock.patch("organizations.models.Organization.objects"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_posts_once_a_day_from_9_am(self):
        self.assertEqual(founder_alert_summary.post_daily_summary(now=NOW - timedelta(hours=1))["status"], "waiting")
        self.assertEqual(founder_alert_summary.post_daily_summary(now=NOW)["status"], "posted")
        self.assertEqual(founder_alert_summary.post_daily_summary(now=NOW + timedelta(hours=2))["status"],
                         "already_posted")
        self.assertEqual(len(self.posts), 1)

    def test_skips_the_day_after_noon(self):
        self.assertEqual(founder_alert_summary.post_daily_summary(now=NOW + timedelta(hours=4))["status"], "missed")
        self.assertEqual(self.posts, [])

    @override_settings(ARTICLES_FOUNDER_ALERT_SUMMARY_ENABLED=False)
    def test_its_own_switch_turns_it_off(self):
        self.assertEqual(founder_alert_summary.post_daily_summary(now=NOW)["status"], "disabled")
        self.assertEqual(self.posts, [])
