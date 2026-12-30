"""Golden alert scenarios and alert invariants (plan F14).

Each scenario rebuilds, on fresh synthetic rows, the shape the 18 Nov 2026
founder catalogue recorded for one organisation, as such a run stops today: an
article that is kept in MLAI Chat, a founder's research, a nightly job. It then
drives the real alert code: the queue functions, the self-heal policy sweep,
the staff alert rules, the nightly digest (B6), the founder stuck sweep and the
founder-journey sweep (detect and deliver). It asserts the exact alerts that
come out: how many receipts, which reason, and the title staff see in Slack.
Nothing leaves the process: Slack is a test double, Content Factory calls are
recorded doubles, and any other HTTP request fails the test.

The invariants below run as table tests over every producer:

- a scheduler-source run never produces a founder receipt;
- every receipt's title is registry copy (``REASON_LABELS``, or the failure
  registry's own founder copy for ``founder_stuck``), never raw error text;
- two sweep passes never give a second receipt for the same (org, run, reason);
- a marked test organisation produces nothing (waits for F1's marker).

No organisation, founder or run here is real; ids and domains are synthetic
and only the shapes follow the catalogue.
"""
from __future__ import annotations

from contextlib import ExitStack
import re
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from workflow_runs.models import ContentFactoryRun

from . import background_job_digest as digest
from . import failure_policy_engine as engine
from . import founder_journey_alerts as alerts
from . import founder_stuck_alerts as stuck
from . import staff_alert_rules as rules
from .models import OrganizationContentConfig
from .p2_foundation import STAMP_KEY, policy_stamp
from .self_heal_testing import ALL_FLAGS_ON, make_p2_org

CHANNEL = "C0000000000"
SLACK = "integrations.services.slack.SlackService.get_client"
CF_ACTION = "content_factory.vibe_marketing_views._call_content_factory_run_action"
SCHEDULER = {"request_source": "mlai_backend_scheduler", "include_expansion": False}
FOUNDER = {"request_source": "roo_slackbot"}
# How every article is asked for: written as text and kept in MLAI Chat.
KEPT = {"delivery_mode": "content_only", "delivery_mode_confirmed": True, "saved_article": True}
# Raw worker text that must never reach a receipt or a Slack line.
RAW_ERROR = "Traceback (most recent call last): secret sk-live-RAWTEXT at founder-raw@example.test"
TITLE = re.compile(r"Founder journey alert: (.+?) \(([a-z0-9_]+)\)\. ")
RAW_MARKERS = ("Traceback", "sk-live-RAWTEXT", "founder-raw@example.test", "most recent call last")
SYSTEM_STOP = {"cancellation_reason": "system_stop", "cancelled_by": "system"}


def acknowledged(**kwargs):
    return {"ok": True, "ts": f"1700000000.{kwargs['client_msg_id'][:6]}"}


def founder_research(**extra):
    return {**FOUNDER, "client_request_id": "island-research:" + uuid4().hex * 2,
            "island_research_brief": {"topic": "synthetic"}, **extra}


class NetworkRefused(AssertionError):
    """A golden scenario tried to reach the network."""


class GoldenFixture(TestCase):
    """Fresh state per scenario, the alert switches on, and every outside seam doubled."""

    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        rollout = override_settings(**{
            **ALL_FLAGS_ON,
            "ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED": True,
            "ARTICLES_STAFF_ALERT_RULES_ENABLED": True,
            "ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED": True,
            "ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE": (self.now - timedelta(days=60)).date().isoformat(),
            "ARTICLES_FOUNDER_JOURNEY_ALERTS_MAX_PER_TICK": 200,
            "CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID": CHANNEL,
            "DEFAULT_BACKEND_URL": "https://api.example.test",
            "COMMUNITY_CHAT_FRONTEND_URL": "https://chat.example.test",
        })
        rollout.enable()
        self.addCleanup(rollout.disable)
        self.texts = []
        self.cf_actions = []
        self.network_calls = []

    def _refuse_network(self, *args, **kwargs):
        self.network_calls.append((args, kwargs))
        raise NetworkRefused("A golden alert scenario must not make an HTTP request.")

    # --- builders ---------------------------------------------------------

    def startup(self, name, domain):
        built = make_p2_org(domain)
        built.organization.name = name
        built.organization.save(update_fields=["name"])
        built.company.name = name
        built.company.save(update_fields=["name"])
        OrganizationContentConfig.objects.get_or_create(organization=built.organization)
        return built

    def make_run(self, built, *, workflow, status, age, request=None, result=None, error=RAW_ERROR, label=None, kept=True):
        """One run, created ``age`` ago with the stamp of its dispatch, carrying raw worker text in ``error`` and ``failure.message``.

        An article is one that MLAI Chat keeps, unless ``kept`` is False: then the older website setup asked for it.
        """
        result = dict(result or {})
        if error and isinstance(result.get("failure"), dict):
            result["failure"] = {"message": error, **result["failure"]}
        marks = KEPT if kept and workflow in alerts.ARTICLE_WORKFLOWS else {}
        run = ContentFactoryRun.objects.create(
            run_id=label or f"run-{uuid4().hex[:12]}", organization=built.organization, domain=built.organization.domain,
            workflow=workflow, status=status,
            run_request={STAMP_KEY: policy_stamp(built.organization), **marks, **(request or {})}, result=result,
            error=error if status not in {"completed", "approval_required", "awaiting_approval"} else "")
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=self.now - age, updated_at=self.now - age)
        run.refresh_from_db()
        return run

    # --- the producers ----------------------------------------------------

    def tick(self, now):
        """One tick of every alert producer.

        ``run_scheduled_discovery`` runs the founder-journey and stuck sweeps
        before ``scheduled_self_heal_sweeps``. The fixtures are hours or days old
        the moment they exist, so this tick runs self-heal, which acts on a stop
        within minutes, first: in production it has long run before the stuck
        sweep's six hours are reached.
        """
        engine.run_policy_sweep(now=now)
        rules.run_alert_rule_sweep(now=now)
        digest.run_background_job_digest_sweep(now=now)
        # The throttled sweep runs on every golden tick, so a second pass
        # proves dedupe by receipt, never by throttle.
        cache.delete(stuck.THROTTLE_KEY)
        stuck.run_founder_stuck_alert_sweep(now=now)
        alerts.run_founder_journey_alert_sweep(now=now)

    def sweep_all(self, now=None):
        """Two ticks a minute apart (the second must add nothing new); returns the Slack texts posted."""
        now = now or self.now
        posted = []
        with ExitStack() as stack:
            client = stack.enter_context(patch(SLACK))
            client.return_value.chat_postMessage.side_effect = acknowledged
            stack.enter_context(patch(CF_ACTION, side_effect=lambda **kwargs: self.cf_actions.append(kwargs) or {}))
            stack.enter_context(patch("requests.sessions.Session.request", side_effect=self._refuse_network))
            self.tick(now)
            self.tick(now + timedelta(minutes=1))
            posted = [call.kwargs["text"] for call in client.return_value.chat_postMessage.call_args_list]
        # Recorded as well as raised: a producer that swallows the error must still fail the scenario.
        self.assertEqual(self.network_calls, [])
        self.texts.extend(posted)
        return posted

    # --- what came out ----------------------------------------------------

    def receipts(self, built=None):
        """Every founder-journey receipt, or one startup's, keyed by alert id."""
        rows = OrganizationContentConfig.objects.all()
        if built is not None:
            rows = rows.filter(organization=built.organization)
        found = {}
        for strategy in rows.values_list("pillar_strategy", flat=True):
            receipts = (strategy or {}).get(alerts.RECEIPTS_KEY) if isinstance(strategy, dict) else None
            found.update({key: value for key, value in (receipts or {}).items() if isinstance(value, dict)})
        return found

    def produced(self, built=None):
        """Sorted (reason, title) of every receipt, plus the global staff receipts."""
        rows = [(receipt["alert_reason"], alerts.REASON_LABELS[receipt["alert_reason"]])
                for receipt in self.receipts(built).values()]
        if built is None:
            rows += [(receipt["alert_reason"], alerts.REASON_LABELS[receipt["alert_reason"]])
                     for receipt in rules.global_alerts(now=self.now)]
        return sorted(rows)

    def assert_titles(self, texts):
        """Each Slack line carries its reason's registry title and no raw worker text."""
        for text in texts:
            for marker in RAW_MARKERS:
                self.assertNotIn(marker, text)
            if text.startswith("Founder stuck:"):
                # founder_stuck names its cause with the failure registry's own copy.
                reason = re.search(r"Reason: (?:([A-Za-z][A-Za-z0-9_.\-]*): )?(.+?)(?: Stuck for| Waiting on| Attempts| Run | Staff console| Alert delivery)", text)
                self.assertIsNotNone(reason, text)
                code, copy = reason.groups()
                entry = stuck._registry_entry(code) if code else None
                expected = {(entry or {}).get("user_message"), stuck.STOPPED}
                self.assertIn(copy, expected, text)
                continue
            match = TITLE.search(text)
            self.assertIsNotNone(match, text)
            label, reason = match.groups()
            self.assertEqual(label, alerts.REASON_LABELS[reason], text)

    def assert_second_pass_adds_nothing(self):
        """A second tick (11 minutes later) keeps every receipt and posts nothing new."""
        before = self.receipts()
        globals_before = rules.global_alerts(now=self.now)
        self.assertEqual(self.sweep_all(now=self.now + timedelta(minutes=11)), [])
        after = self.receipts()
        self.assertEqual(set(after), set(before))
        self.assertEqual([receipt["state"] for receipt in after.values()],
                         [before[key]["state"] for key in after])
        self.assertEqual(len(rules.global_alerts(now=self.now)), len(globals_before))

    # --- the catalogue shapes (founder-issues-2026-11-18) --------------------

    def build_175_history(self):
        """Org 175 on 18 Nov: nine failed nightly refreshes (NO_KEYWORDS) 3 to 4 weeks old, plus one unstamped."""
        built = self.startup("Collab synthetic", "collab.example.test")
        for day in range(9):
            self.make_run(built, workflow="island_refresh", status="failed", age=timedelta(days=21 + day, hours=3),
                          request=SCHEDULER, result={"error_code": "NO_KEYWORDS"}, label=f"collab-night-{day}")
        self.make_run(built, workflow="island_refresh", status="failed", age=timedelta(days=31), request={},
                      result={"error_code": "NO_KEYWORDS"}, label="collab-unstamped")
        return built

    def build_175_streak(self):
        """The same nine nights while they still happen: the last nine Melbourne nights in a row."""
        built = self.startup("Collab streak synthetic", "collab-streak.example.test")
        for day in range(9):
            self.make_run(built, workflow="island_refresh", status="failed", age=timedelta(days=day, hours=1),
                          request=SCHEDULER, result={"error_code": "NO_KEYWORDS"}, label=f"collab-streak-{day}")
        return built

    def build_200(self):
        """Org 200 Maxbiz: one nightly SYNC_FAILED with no reason; every other night completed."""
        built = self.startup("Maxbiz synthetic", "maxbiz.example.test")
        for day in range(1, 9):
            failed = day == 5
            self.make_run(built, workflow="island_refresh", status="failed" if failed else "completed",
                          age=timedelta(days=day, hours=1), request=SCHEDULER, label=f"maxbiz-night-{day}",
                          result={"error_code": "SYNC_FAILED"} if failed else {}, error=RAW_ERROR if failed else "")
        return built

    def build_173(self):
        """Org 173 La Vie: two articles stopped this morning, one for the founder's customer, one for a reason of ours."""
        built = self.startup("La Vie synthetic", "lavie.example.test")
        self.make_run(built, workflow="confirmed_topic", status="failed", age=timedelta(hours=5), request=FOUNDER,
                      label="lavie-5388", result={"error_code": "COMPANY_CONTEXT_INCOMPLETE",
                                                  "failure": {"code": "COMPANY_CONTEXT_INCOMPLETE", "stage": "load_context"}})
        self.make_run(built, workflow="confirmed_topic", status="failed", age=timedelta(hours=4), request=FOUNDER,
                      label="lavie-5391", result={"error_code": "IMAGE_GENERATION_FAILED",
                                                  "failure": {"code": "IMAGE_GENERATION_FAILED", "stage": "generate_content_images"}})
        return built

    def build_124(self):
        """Org 124 Pawshare: four articles that stopped for two causes, all older than self-heal goes on trying."""
        built = self.startup("Pawshare synthetic", "pawshare.example.test")
        for label, days, status, code in (("5131", 11, "failed", "INSUFFICIENT_SOURCE_SUPPORT"),
                                          ("5133", 11, "failed", "INSUFFICIENT_SOURCE_SUPPORT"),
                                          ("5159", 10, "blocked", "EDITORIAL_REJECTED"),
                                          ("5241", 7, "blocked", "EDITORIAL_REJECTED")):
            self.make_run(built, workflow="article_generation", status=status, age=timedelta(days=days), request=FOUNDER,
                          result={"error_code": code, "failure": {"code": code}}, label=f"pawshare-{label}")
        return built

    def build_209(self):
        """Org 209 Lilia: three research runs and a first look for topics that found nothing, no topics of their own.

        The eight points-blocked research runs are absent: since A18 the backend
        refuses research below the floor before any run row exists.
        """
        built = self.startup("Lilia synthetic", "lilia.example.test")
        for index in range(3):
            self.make_run(built, workflow="island_refresh", status="failed", age=timedelta(days=6 - index),
                          request=founder_research(), label=f"lilia-research-{index}",
                          result={"error_code": "NO_OPPORTUNITIES", "failure": {"code": "NO_OPPORTUNITIES"}})
        self.make_run(built, workflow="auto_discovery", status="failed", age=timedelta(days=8), request=FOUNDER,
                      label="lilia-discovery", result={"error_code": "VALIDATION_ERROR", "failure": {"code": "VALIDATION_ERROR"}})
        return built

    def build_30(self):
        """Org 30 Tala: four articles the founder stopped, one that we stopped, and what the older website setup left."""
        built = self.startup("Tala synthetic", "tala.example.test")
        for index, days in enumerate((15, 12, 9, 6)):
            self.make_run(built, workflow="confirmed_topic", status="cancelled", age=timedelta(days=days), request=FOUNDER,
                          error="", label=f"tala-owner-{index}",
                          result={"cancellation_reason": "owner_cancelled", "cancelled_by": "owner"})
        self.make_run(built, workflow="article_system_setup", status="failed", age=timedelta(days=14), request=FOUNDER,
                      label="tala-setup", result={"error_code": "SETUP_ROUTE_GENERATION_FAILED"})
        self.make_run(built, workflow="confirmed_topic", status="failed", age=timedelta(days=13), request=FOUNDER,
                      label="tala-4978", result={"error_code": "IMAGE_GENERATION_FAILED"}, kept=False)
        self.make_run(built, workflow="confirmed_topic", status="cancelled", age=timedelta(days=2), request=FOUNDER,
                      error="", label="tala-system", result=SYSTEM_STOP)
        return built

    def build_87(self):
        """Org 87 Vyavos: three empty research nights (completed empty since B23), then out of points."""
        built = self.startup("Vyavos synthetic", "vyavos.example.test")
        for day in (11, 8, 7):
            self.make_run(built, workflow="auto_discovery", status="completed", age=timedelta(days=day), error="",
                          request={**FOUNDER, "client_request_id": alerts.AUTOMATION_RESEARCH_REQUEST_PREFIX + uuid4().hex},
                          result={"outcome": "empty", "empty_reason": "no_opportunities"}, label=f"vyavos-night-{day}")
        return built

    def build_all(self):
        return [builder() for builder in (self.build_175_history, self.build_175_streak, self.build_200, self.build_173,
                                          self.build_124, self.build_209, self.build_30, self.build_87)]


STREAK = ("background_job_failing", alerts.REASON_LABELS["background_job_failing"])
STOPPED = ("run_terminal", alerts.REASON_LABELS["run_terminal"])
BLOCKED = ("run_blocked", alerts.REASON_LABELS["run_blocked"])
CAPPED = ("self_heal_capped", alerts.REASON_LABELS["self_heal_capped"])
TEAM_ITEM = ("our_team_item", alerts.REASON_LABELS["our_team_item"])
CODELESS = ("codeless_terminal", alerts.REASON_LABELS["codeless_terminal"])


class GoldenScenarioTests(GoldenFixture):
    """One catalogue organisation per test, each on fresh state; exact receipts and titles."""

    def by_reason(self, reason):
        return [receipt for receipt in self.receipts().values() if receipt["alert_reason"] == reason]

    def text_for(self, reason, run_id=None):
        found = [text for text in self.texts if f"({reason})." in text and (run_id is None or f"Run {run_id}." in text)]
        self.assertEqual(len(found), 1, (reason, run_id, self.texts))
        return found[0]

    def test_org_175_nine_old_failed_nights_give_zero_receipts_and_no_self_heal(self):
        built = self.build_175_history()
        before = {run.pk: dict(run.result) for run in ContentFactoryRun.objects.all()}
        strategy = dict(built.config.pillar_strategy or {})
        self.assertEqual(self.sweep_all(), [])
        self.assertEqual(self.produced(), [])
        self.assertEqual(self.cf_actions, [])
        # Self-heal never touched them: no recode, no rung, no strategy budget spent (A2).
        for run in ContentFactoryRun.objects.all():
            self.assertEqual(run.result, before[run.pk])
        built.config.refresh_from_db()
        self.assertEqual((built.config.pillar_strategy or {}).get("self_heal"), strategy.get("self_heal"))
        self.assert_second_pass_adds_nothing()

    def test_org_175_a_live_nine_night_streak_gives_one_digest_alert(self):
        # Anchor the fixture after midnight so the oldest run stays in the nine-night window.
        self.now = timezone.localtime(self.now, digest.LOCAL).replace(
            hour=12, minute=0, second=0, microsecond=0,
        )
        self.build_175_streak()
        texts = self.sweep_all()
        self.assertEqual(self.produced(), [STREAK])
        (receipt,) = self.receipts().values()
        self.assertIsNone(receipt["run_id"])
        self.assertEqual((receipt["details"]["nights"], receipt["details"]["last_code"]), (9, "NO_KEYWORDS"))
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].startswith("Founder journey alert: A startup's nightly job failed three nights running"
                                            " (background_job_failing)."), texts[0])
        self.assertEqual(self.cf_actions, [])
        self.assert_titles(self.texts)
        self.assert_second_pass_adds_nothing()

    def test_org_200_one_failed_night_gives_nothing(self):
        self.build_200()
        self.assertEqual(self.sweep_all(), [])
        self.assertEqual(self.produced(), [])
        self.assert_second_pass_adds_nothing()

    def test_org_173_la_vie_one_text_per_stopped_article_and_a_stuck_one_after_six_hours(self):
        self.build_173()
        texts = self.sweep_all()
        self.assertEqual(self.produced(), sorted([STOPPED, STOPPED, TEAM_ITEM]))
        self.assertEqual(len(texts), 2)
        self.assertTrue(self.text_for("run_terminal", "lavie-5388").startswith("COMPANY_CONTEXT_INCOMPLETE blocks this run."))
        # The staff item is already the primary notification for this incident.
        self.assertTrue(self.text_for("our_team_item", "lavie-5391").startswith("IMAGE_GENERATION_FAILED blocks this run."))
        (duplicate,) = [receipt for receipt in self.by_reason("run_terminal") if receipt["run_id"] == "lavie-5391"]
        self.assertEqual(duplicate["state"], "grouped")
        self.assertEqual(duplicate["grouped_into"], self.by_reason("our_team_item")[0]["alert_id"])
        self.assert_titles(self.texts)
        self.assert_second_pass_adds_nothing()
        # Nobody took care of it: the newest article is told once more, by its founder's name.
        (founder_waits,) = self.sweep_all(now=self.now + timedelta(hours=3))
        self.assertTrue(founder_waits.startswith("Founder stuck:"), founder_waits)
        self.assertIn("Step: Writing an article.", founder_waits)
        self.assertIn("Reason: IMAGE_GENERATION_FAILED: ", founder_waits)
        self.assertIn("Run lavie-5391.", founder_waits)
        self.assert_titles(self.texts)
        self.assertEqual(self.sweep_all(now=self.now + timedelta(hours=4)), [])
        self.assertEqual(self.cf_actions, [])

    def test_org_124_pawshare_one_alert_per_cause(self):
        self.build_124()
        texts = self.sweep_all()
        # self_heal_capped and run_terminal share one receipt per (workflow, code) (B5); run_blocked is per run.
        # The stuck sweep stays quiet: self-heal has already told that it gave up.
        self.assertEqual(self.produced(), sorted([CAPPED, CAPPED, STOPPED, BLOCKED, BLOCKED]))
        self.assertEqual(len(texts), 5)
        self.assertEqual(sorted(receipt["details"]["original_code"] for receipt in self.by_reason("self_heal_capped")),
                         ["EDITORIAL_REJECTED", "INSUFFICIENT_SOURCE_SUPPORT"])
        self.assertEqual(sorted(receipt["run_id"] for receipt in self.by_reason("run_blocked")),
                         ["pawshare-5159", "pawshare-5241"])
        # The capped stop is recorded beside the original code, never over it (B2).
        for run in ContentFactoryRun.objects.all():
            self.assertNotIn(run.result["error_code"], alerts.SELF_HEAL_STOP_CODES)
        self.assertEqual(self.cf_actions, [])
        self.assert_titles(self.texts)
        self.assert_second_pass_adds_nothing()

    def test_org_209_lilia_one_alert_per_cause_of_a_founders_research(self):
        self.build_209()
        texts = self.sweep_all()
        self.assertEqual(self.produced(), [STOPPED, STOPPED])
        self.assertEqual(len(texts), 2)
        # Three failed founder research runs with one cause are one alert (A2 audience, B5 slot).
        (research,) = [text for text in texts if "Workflow island_refresh." in text]
        self.assertTrue(research.startswith("NO_OPPORTUNITIES blocks this run."), research)
        self.assertTrue(self.text_for("run_terminal", "lilia-discovery").startswith("VALIDATION_ERROR blocks this run."))
        # A research is never asked for a second time without its founder.
        self.assertEqual(self.cf_actions, [])
        self.assert_titles(self.texts)
        self.assert_second_pass_adds_nothing()

    def test_org_30_tala_one_text_for_our_own_stop_and_nothing_for_the_founders_or_for_history(self):
        self.build_30()
        texts = self.sweep_all()
        self.assertEqual(self.produced(), sorted([STOPPED, CODELESS]))
        self.assertEqual(len(texts), 1)
        self.assertEqual({receipt["run_id"] for receipt in self.receipts().values()}, {"tala-system"})
        (duplicate,) = self.by_reason("run_terminal")
        self.assertEqual(duplicate["state"], "grouped")
        self.assertEqual(duplicate["grouped_into"], self.by_reason("codeless_terminal")[0]["alert_id"])
        # What the older website setup left is history: nothing tries it again either.
        self.assertEqual(self.cf_actions, [])
        for run in ContentFactoryRun.objects.exclude(run_id="tala-system"):
            self.assertNotIn("self_heal_v1", run.result)
        self.assert_titles(self.texts)
        self.assert_second_pass_adds_nothing()


@override_settings(CONTENT_FACTORY_URL="https://content-factory.test", CONTENT_FACTORY_API_KEY="cf-key",
                   ROO_API_KEY="golden-roo-key", INTERNAL_API_KEY="golden-roo-key")
class VyavosScenarioTests(GoldenFixture):
    """Org 87 Vyavos: three empty research nights, then out of points (B23, B18)."""

    def setUp(self):
        super().setUp()
        from core.models import User
        from integrations.services.research_automations import create_or_update_research_automation
        from .models import NotificationChannelType, NotificationConsentState
        self.built = self.build_87()
        org = self.built.organization
        org.competitors, org.seed_keywords = ["competitor.example.test"], ["clinic ops"]
        org.save(update_fields=["competitors", "seed_keywords"])
        self.user = User.objects.create_user(email=f"vyavos-{uuid4().hex[:6]}@synthetic.example.test")
        self.user.slack_id = "U_VYAVOS"
        self.user.save(update_fields=["slack_id"])
        self.automation = create_or_update_research_automation(
            domain=org.domain, channel_type=NotificationChannelType.EMAIL, route_id=self.user.email, user=self.user,
            timezone_name="Australia/Melbourne", frequency_per_day=1, local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE)
        OrganizationContentConfig.objects.filter(organization=org).update(daily_discovery_enabled=True)

    def night(self, day):
        from datetime import datetime, timezone as dt_timezone
        from .models import AutomationRun, AutomationRunStatus
        scheduled = datetime(2026, 3, 23, 21, 0, tzinfo=dt_timezone.utc) + timedelta(days=day)
        return AutomationRun.objects.create(
            automation=self.automation, scheduled_for_at=scheduled, local_date=(scheduled + timedelta(hours=11)).date(),
            slot_index=0, status=AutomationRunStatus.QUEUED, content_factory_run_id=f"vyavos-cf-{day}",
            idempotency_key=f"research-automation:vyavos-golden:{day}:0")

    def empty_callback(self, run):
        from django.urls import reverse
        from integrations.services.notification_adapters import notification_context_for_run
        from rest_framework.test import APIClient
        client = APIClient()
        client.credentials(HTTP_X_API_KEY="golden-roo-key")
        response = client.post(reverse("content_factory_callback"), {
            "event_type": "research_empty", "job_id": run.content_factory_run_id, "run_id": run.content_factory_run_id,
            "domain": self.built.organization.domain, "workflow": "auto_discovery", "outcome": "empty",
            "empty_reason": "no_opportunities", "empty_detail_code": "NO_OPPORTUNITIES",
            "notification_context": notification_context_for_run(run)}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def test_org_87_empty_nights_and_a_points_pause_give_no_alert_and_one_notice_each(self):
        from datetime import datetime, timezone as dt_timezone
        from integrations.services.article_generation import InsufficientRooPointsError
        from integrations.services.research_automations import run_research_automation_scheduler
        from .models import NotificationDelivery, ResearchAutomationStatus
        with patch("integrations.services.notification_adapters._send_email", return_value=(True, "email-1", {})) as email:
            for day in range(3):
                run = self.night(day)
                self.empty_callback(run)
                self.empty_callback(run)  # A replayed callback counts once.
            refusal = InsufficientRooPointsError({"message": "Finding topics uses 6 points. You have 2.",
                                                  "error_code": "INSUFFICIENT_ROO_POINTS", "required_points": 6,
                                                  "current_balance": 2, "cost_points": 6})
            with patch("integrations.services.research_automations._content_factory_balance_for_user", return_value=2), \
                    patch("integrations.services.research_automations.charge_content_factory_topic_generation_for_user",
                          side_effect=refusal), \
                    patch("content_factory.vibe_marketing_views._queue_content_factory_run") as dispatch:
                first = datetime(2026, 3, 27, 21, 5, tzinfo=dt_timezone.utc)
                for day in range(3):  # 14 Nov onwards: blocked every night for points.
                    run_research_automation_scheduler(now=first + timedelta(days=day))
            dispatch.assert_not_called()
            texts = self.sweep_all()
        self.assertEqual(texts, [])
        self.assertEqual(self.produced(), [])
        self.assertEqual(NotificationDelivery.objects.filter(event_type="research_empty").count(), 1)
        self.assertEqual(NotificationDelivery.objects.filter(event_type="automation_paused_points").count(), 1)
        self.assertEqual(email.call_count, 2)
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.PAUSED)
        self.assert_second_pass_adds_nothing()


SCHEDULER_PRINCIPAL = {"run_owner_v1": {"identity": {"principal": {"kind": alerts.SCHEDULER_PRINCIPAL_KIND}}}}


class AlertInvariantTests(GoldenFixture):
    """Table tests over every producer."""

    def scheduler_runs(self, built):
        """Every scheduler shape: stamped source, the unstamped nightly refresh, and the scheduler principal of older rows."""
        rows = (
            ("island_refresh", "failed", SCHEDULER, {"error_code": "NO_KEYWORDS"}, timedelta(hours=8)),
            ("island_refresh", "blocked", SCHEDULER, {"error_code": "SYNC_FAILED", "failure": {"action": {"id": "x"}}},
             timedelta(days=4)),
            ("island_refresh", "denied", SCHEDULER, {"failure": {"code": "COMPANY_CONTEXT_INCOMPLETE"}},
             timedelta(hours=8)),
            ("island_refresh", "cancelled", SCHEDULER, {}, timedelta(hours=8)),
            ("island_refresh", "failed", {}, {"error_code": "ISLAND_RESEARCH_FAILED"}, timedelta(hours=8)),
            ("topic_discovery", "failed", SCHEDULER, {"error_code": "TERMINAL_CODE_MISSING"}, timedelta(hours=8)),
            ("auto_discovery", "awaiting_confirmation", SCHEDULER, {}, timedelta(days=4)),
            ("article_generation", "failed", SCHEDULER, {"error_code": "IMAGE_GENERATION_FAILED"}, timedelta(hours=8)),
            ("article_generation", "failed", SCHEDULER, {"error_code": "RUN_BUDGET_EXHAUSTED"}, timedelta(hours=8)),
            ("article_generation", "queued", SCHEDULER, {}, timedelta(minutes=30)),
            ("confirmed_topic", "cancelled", SCHEDULER, SYSTEM_STOP, timedelta(hours=8)),
            ("confirmed_topic", "cancelled", FOUNDER, {**SYSTEM_STOP, **SCHEDULER_PRINCIPAL}, timedelta(hours=8)),
            ("confirmed_topic", "failed", FOUNDER, {"error_code": "IMAGE_GENERATION_FAILED", **SCHEDULER_PRINCIPAL},
             timedelta(hours=8)),
        )
        return [self.make_run(built, workflow=workflow, status=status, request=request, result=result, age=age,
                              label=f"scheduler-{index}-{workflow}-{status}")
                for index, (workflow, status, request, result, age) in enumerate(rows)]

    def test_a_scheduler_run_never_produces_a_founder_receipt(self):
        built = self.startup("Scheduler synthetic", "scheduler.example.test")
        runs = self.scheduler_runs(built)
        for run in runs:
            with self.subTest(run=run.run_id):
                self.assertTrue(alerts.is_scheduler_run(run))
                self.assertEqual(alerts.run_alert_reasons(run, now=self.now), [])
        # Every producer that is handed a run: the queue function, its batch twin and the engine's alert.
        for run in runs:
            for reason in sorted(alerts.ALERT_REASONS - {"founder_stuck"}):
                with self.subTest(run=run.run_id, reason=reason):
                    alerts.queue_founder_journey_alert(organization=built.organization, alert_reason=reason, run=run)
                    engine._alert(run, reason)
        batch = alerts.queue_founder_journey_alerts_batch(
            [{"organization": built.organization, "alert_reason": reason, "run": run}
             for run in runs for reason in sorted(alerts.ALERT_REASONS - {"founder_stuck"})])
        self.assertEqual(batch, {"ids": [], "created": 0})
        # And every sweep, twice.
        self.assertEqual(self.sweep_all(), [])
        self.assertEqual(self.sweep_all(now=self.now + timedelta(minutes=11)), [])
        self.assertEqual(self.produced(), [])
        for run in ContentFactoryRun.objects.all():
            with self.subTest(run=run.run_id):
                self.assertEqual(alerts._receipts_in(run.result), {})
                self.assertNotIn("stop", (run.result.get("self_heal_v1") or {}))
        self.assertEqual(self.cf_actions, [])

    def test_every_receipt_title_is_registry_copy_never_raw_error_text(self):
        self.assertEqual(alerts.ALERT_REASONS - set(alerts.REASON_LABELS), set())
        self.build_all()
        built = self.startup("Every reason synthetic", "every-reason.example.test")
        run = self.make_run(built, workflow="article_generation", status="failed", age=timedelta(hours=8),
                            request=FOUNDER, label="every-reason",
                            result={"error_code": "RAW_CODE_X", "failure": {"code": "RAW_CODE_X"},
                                    "error_message": RAW_ERROR})
        raw_details = {"message": RAW_ERROR, "error": RAW_ERROR, "reason": RAW_ERROR, "detail_code": "SAFE_CODE"}
        for reason in sorted(alerts.ALERT_REASONS - {"founder_stuck"}):
            alerts.queue_founder_journey_alert(organization=built.organization, alert_reason=reason, run=run,
                                               details=raw_details)
        stuck._queue([stuck.StuckCondition(organization_id=built.organization.pk, slot="golden-raw", kind="run_stopped",
                                           step="article_generation", code="RAW_CODE_X", stuck_since=self.now,
                                           details={"run_id": run.run_id, "error": RAW_ERROR})],
                     organization_ids={built.organization.pk})
        texts = self.sweep_all()
        receipts = self.receipts()
        self.assertGreaterEqual(len(texts), len(alerts.ALERT_REASONS))
        self.assertEqual(len(texts), sum(receipt["state"] == "sent" for receipt in receipts.values()))
        for receipt in receipts.values():
            if receipt["state"] == "grouped":
                self.assertEqual(receipts[receipt["grouped_into"]]["state"], "sent")
        self.assert_titles(texts)
        stored = repr(receipts) + repr(rules.global_alerts(now=self.now))
        for marker in RAW_MARKERS:
            self.assertNotIn(marker, stored)
        for receipt in receipts.values():
            self.assertIn(receipt["alert_reason"], alerts.REASON_LABELS)

    def test_two_sweep_passes_never_give_a_second_receipt_for_one_org_run_and_reason(self):
        self.build_all()
        first = self.sweep_all()
        self.assertTrue(first)
        # Alert ids are per organisation: no (org, run, reason) holds two receipts.
        per_org = [(config.organization_id, receipt["run_id"], receipt["alert_reason"])
                   for config in OrganizationContentConfig.objects.all()
                   for receipt in alerts._receipts_in(config.pillar_strategy).values() if receipt.get("run_id")]
        self.assertTrue(per_org)
        self.assertEqual(len(per_org), len(set(per_org)))
        self.assert_second_pass_adds_nothing()
        # A run whose result was replaced wholesale (a status poll) adopts its receipt, never a second one.
        for row in ContentFactoryRun.objects.all():
            ContentFactoryRun.objects.filter(pk=row.pk).update(
                result={key: value for key, value in row.result.items() if key != alerts.RECEIPTS_KEY})
        before = set(self.receipts())
        self.assertEqual(self.sweep_all(now=self.now + timedelta(minutes=22)), [])
        self.assertEqual(set(self.receipts()) - before, set())

    def test_a_marked_test_organization_produces_nothing(self):
        """F1: build_all() on organisations carrying the test-org marker gives no receipt or Slack line."""
        from . import founder_test_orgs
        built = self.build_all()
        for item in built:
            founder_test_orgs.set_marker(item.organization, marked=True, reason="golden fixture", now=self.now)
        self.assertEqual(founder_test_orgs.test_organization_ids(), {item.organization.pk for item in built})
        self.assertEqual(self.sweep_all(), [])
        self.assertEqual(self.produced(), [])
        # Self-heal never picks a marked organisation, so no Content Factory action is made.
        self.assertEqual(self.cf_actions, [])
        self.assertEqual(self.sweep_all(now=self.now + timedelta(minutes=11)), [])
        self.assertEqual(self.produced(), [])
