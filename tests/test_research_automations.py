import base64
import hmac
import hashlib
import json
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from django.core import signing
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIClient

from content_factory.founder_journey_testing import make_new_journey_org
from content_factory.models import (
    AutomationRun,
    AutomationRunStatus,
    ContentFactoryJob,
    NotificationChannel,
    NotificationChannelType,
    NotificationConsentState,
    NotificationDelivery,
    NotificationDeliveryStatus,
    OrganizationContentConfig,
    ResearchAutomation,
    ResearchAutomationStatus,
)
from content_analytics.models import ArticlePerformanceReport
from core.models import User
from integrations.services.notification_adapters import (
    AUTOMATION_ACTION_SALT,
    _article_performance_digest,
    _plain_topic_message,
    _topic_email_html,
    _topic_email_message_data,
    _topic_slack_blocks,
    _whatsapp_topic_variables,
    build_action_url,
    notification_context_for_run,
    send_content_ready,
    send_topic_selection,
)
from integrations.services.article_generation import InsufficientRooPointsError
from integrations.services.research_automations import (
    STUCK_RUN_TIMEOUT_SECONDS,
    create_or_update_research_automation,
    ensure_due_automation_runs,
    fail_stuck_automation_runs,
    run_research_automation_scheduler,
)
from organizations.models import Organization
from roo.models import Ledger
from workflow_runs.models import ContentFactoryRun


class DailyResearchPolicyTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.org = Organization.objects.create(name="Daily", domain="daily-policy.test")
        self.config = OrganizationContentConfig.objects.create(organization=self.org, daily_discovery_enabled=True)
        self.channel = NotificationChannel.objects.create(organization=self.org, channel_type="whatsapp", route_id="+61400000001", consent_state="active")
        self.automation = ResearchAutomation.objects.create(organization=self.org, notification_channel=self.channel,
            timezone="Australia/Melbourne", metadata={"daily_research": {"last_engaged_at": (self.now - timedelta(days=10)).isoformat()}})
        ResearchAutomation.objects.filter(pk=self.automation.pk).update(created_at=self.now - timedelta(days=10))
        self.automation.refresh_from_db()

    def sent(self, days_ago, *, slot=0, sent=True, preference_ids=None):
        when = self.now - timedelta(days=days_ago)
        run = AutomationRun.objects.create(automation=self.automation, scheduled_for_at=when, local_date=when.date(),
            slot_index=slot, idempotency_key=f"{days_ago}:{slot}", status="topic_selection_sent")
        NotificationDelivery.objects.create(automation_run=run, channel=self.channel, event_type="topic_selection",
            idempotency_key=f"delivery:{days_ago}:{slot}", status="sent" if sent else "failed", delivered_at=when if sent else None,
            request_payload={"options": [{"keyword": "compost"}], "daily_preference_ids": preference_ids or []})
        return run

    def test_three_delivered_days_pause_research_and_late_callback_before_fourth_send(self):
        from integrations.services.daily_research_policy import pause_if_unanswered
        for day in [1, 2, 3]: self.sent(day)
        queued = AutomationRun.objects.create(automation=self.automation, scheduled_for_at=self.now, local_date=self.now.date(), idempotency_key="today")
        self.assertTrue(pause_if_unanswered(self.org, now=self.now))
        self.automation.refresh_from_db(); self.config.refresh_from_db(); queued.refresh_from_db()
        self.assertEqual(self.automation.status, "paused")
        self.assertFalse(self.config.daily_discovery_enabled)
        self.assertEqual(queued.status, "cancelled")
        with patch("integrations.services.notification_adapters._fan_out_event") as send:
            self.assertEqual(send_topic_selection({"notification_context": notification_context_for_run(queued), "selection": {"options": [{"keyword": "new"}]}}), [])
            send.assert_not_called()
        self.assertEqual(ensure_due_automation_runs(now=self.now), [])

    def test_failed_manual_and_same_day_deliveries_do_not_inflate_missed_days(self):
        from integrations.services.daily_research_policy import pause_if_unanswered
        self.sent(1); self.sent(1, slot=1); self.sent(2, sent=False); self.sent(3, slot=100)
        self.assertFalse(pause_if_unanswered(self.org, now=self.now))

    def test_response_resets_window_and_resumes_auto_pause_but_not_manual_pause(self):
        from integrations.services.daily_research_policy import pause_if_unanswered, record_engagement, record_manual_pause
        for day in [1, 2, 3]: self.sent(day)
        self.assertTrue(pause_if_unanswered(self.org, now=self.now))
        record_engagement(self.org, resume=True, now=self.now)
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, "active")
        self.assertFalse(pause_if_unanswered(self.org, now=self.now + timedelta(hours=1)))
        record_manual_pause(self.org)
        record_engagement(self.org, resume=True, now=self.now + timedelta(hours=2))
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, "paused")

    def test_only_successful_delivery_consumes_preference_and_cooldown_expires(self):
        from integrations.services.daily_research_policy import daily_topic_policy
        from workflow_runs.models import ContentFactoryRun
        ContentFactoryRun.objects.create(run_id="my-island", organization=self.org, workflow="island_refresh", status="completed",
            result={"island_research_selection": {"daily_priority_events": [{"id": "new-island", "created_at": self.now.isoformat(), "keywords": ["compost"]}]}})
        current = self.sent(0, sent=False, preference_ids=["new-island"])
        policy = daily_topic_policy(current, now=self.now)
        self.assertEqual(policy["recent_topics"], [])
        self.assertEqual([p["id"] for p in policy["preferences"]], ["new-island"])
        NotificationDelivery.objects.filter(automation_run=current).update(status="sent", delivered_at=self.now)
        policy = daily_topic_policy(current, now=self.now)
        self.assertEqual(policy["preferences"], [])
        self.assertEqual(policy["recent_topics"][0]["keyword"], "compost")
        self.assertEqual(daily_topic_policy(current, now=self.now + timedelta(days=8))["recent_topics"], [])

    def test_custom_topics_and_existing_selections_exclude_unchosen_and_other_startups(self):
        from integrations.services.daily_research_policy import daily_topic_policy
        from workflow_runs.models import ContentFactoryRun
        ContentFactoryRun.objects.create(run_id="custom-seed", organization=self.org, workflow="auto_discovery", status="completed",
            run_request={"custom_topic_keyword": "balcony gardens"})
        ContentFactoryRun.objects.create(run_id="existing-selection", organization=self.org, workflow="island_refresh", status="completed",
            result={"island_research_selection": {"selected_ids": ["chosen"]}, "suggested_islands": [
                {"id": "chosen", "keywords": [{"keyword": "compost"}]}, {"id": "unchosen", "keywords": [{"keyword": "cars"}]}]})
        other = Organization.objects.create(name="Other", domain="other-policy.test")
        ContentFactoryRun.objects.create(run_id="other-seed", organization=other, workflow="auto_discovery", status="completed",
            run_request={"custom_topic_keyword": "cars"})
        preferences = daily_topic_policy(self.sent(0, sent=False), now=self.now)["preferences"]
        self.assertEqual({k for p in preferences for k in p["keywords"]}, {"balcony gardens", "compost"})

    def test_direct_custom_island_gets_one_preference_without_double_counting_managed_islands(self):
        from integrations.services.daily_research_policy import daily_topic_policy
        from content_factory.models import ContentIsland
        from workflow_runs.models import ContentFactoryRun
        ContentIsland.objects.create(organization=self.org, slug="direct", name="Direct", pillar_keyword="gardening", origin="manual", status="visible")
        ContentIsland.objects.create(organization=self.org, slug="managed", name="Managed", pillar_keyword="compost", origin="manual", status="visible")
        ContentFactoryRun.objects.create(run_id="managed-owner", organization=self.org, workflow="island_refresh", status="completed",
            result={"island_research_selection": {"managed_slugs": ["managed"]}})
        policy = daily_topic_policy(self.sent(0, sent=False), now=self.now)
        self.assertEqual([p["keywords"] for p in policy["preferences"]], [["gardening"]])


class _Response:
    def __init__(self, status_code=202, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def _queued_content_factory_run(run_id):
    """The automation dispatcher now receives a durable local run, not HTTP."""
    return SimpleNamespace(run_id=run_id, status="queued", run_request={}, error="")


def _started(run_id):
    """What starting an article answers."""
    return Response({"run_id": run_id, "runId": run_id, "status": "queued"}, status=status.HTTP_202_ACCEPTED)


@override_settings(
    CONTENT_FACTORY_URL="https://content-factory.test",
    CONTENT_FACTORY_API_KEY="cf-key",
    DEFAULT_BACKEND_URL="https://api.test",
)
class ResearchAutomationSchedulerTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name="Automation Co",
            domain="automation.example.com",
            competitors=["competitor.example.com"],
            seed_keywords=["automation keyword"],
        )
        # mlai.au is the only free-listed domain (billing skipped entirely).
        self.free_org = Organization.objects.create(
            name="MLAI",
            domain="mlai.au",
            competitors=["competitor.example.com"],
            seed_keywords=["automation keyword"],
        )
        self.user = User.objects.create_user(email="writer@example.com")
        self.user.slack_id = "U_WRITER"
        self.user.save(update_fields=["slack_id"])

    @patch("integrations.services.research_automations._content_factory_balance_for_user", return_value=10)
    @patch("integrations.services.research_automations.charge_content_factory_topic_generation_for_user")
    @patch("content_factory.vibe_marketing_views._queue_content_factory_run")
    def test_scheduler_dispatches_due_email_run_with_notification_context_once(self, mock_queue, mock_charge, _mock_balance):
        mock_queue.return_value = _queued_content_factory_run("discovery-run-1")
        ledger = Ledger.objects.create(user=self.user, kind="SPEND", source="CONTENT_FACTORY", delta=-3)
        mock_charge.return_value = (self.user, ledger, 3)
        automation = create_or_update_research_automation(
            domain="automation.example.com",
            channel_type=NotificationChannelType.EMAIL,
            route_id="writer@example.com",
            user=self.user,
            timezone_name="Australia/Melbourne",
            frequency_per_day=2,
            local_send_times=["08:00", "16:00"],
            consent_state=NotificationConsentState.ACTIVE,
        )

        now = datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        first = run_research_automation_scheduler(now=now)
        second = run_research_automation_scheduler(now=now)

        self.assertEqual(first["queued"], 1)
        self.assertEqual(second["queued"], 0)
        self.assertEqual(mock_queue.call_count, 1)
        self.assertEqual(mock_queue.call_args.kwargs["endpoint"], "discovery")
        self.assertEqual(mock_queue.call_args.kwargs["workflow"], "auto_discovery")
        mock_charge.assert_called_once()

        run = AutomationRun.objects.get(automation=automation)
        self.assertEqual(run.status, AutomationRunStatus.QUEUED)
        self.assertEqual(run.content_factory_run_id, "discovery-run-1")
        payload = mock_queue.call_args.kwargs["payload"]
        self.assertEqual(payload["domain"], "automation.example.com")
        self.assertEqual(payload["user_email"], "writer@example.com")
        self.assertEqual(payload["requested_topic_count"], 3)
        # Billing actor (wallet owner) is separate from the Slack delivery route.
        # Discovery now charges at dispatch and records the charged ledger.
        self.assertEqual(payload["requested_by_slack_user_id"], "U_WRITER")
        self.assertNotIn("slack_user_id", payload)
        self.assertEqual(mock_charge.call_args.kwargs["resolved_domain"], "automation.example.com")
        self.assertTrue(
            ContentFactoryJob.objects.filter(job_id="discovery-run-1", billing_status="charged", billing_ledger_id=ledger.pk).exists()
        )
        self.assertEqual(payload["notification_context"]["automation_id"], str(automation.id))
        self.assertEqual(payload["notification_context"]["automation_run_id"], str(run.id))
        self.assertEqual(payload["notification_context"]["channel_type"], "email")
        self.assertEqual(payload["notification_context"]["channel_route_id"], str(automation.notification_channel_id))

    @patch("content_factory.vibe_marketing_views._queue_content_factory_run")
    def test_scheduler_dispatches_free_domain_run_with_user(self, mock_queue):
        # mlai.au is free-listed, so billing is skipped even when a wallet
        # identity is available for attribution.
        mock_queue.return_value = _queued_content_factory_run("discovery-free-1")
        automation = create_or_update_research_automation(
            domain="mlai.au",
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61401099433",
            user=self.user,
            timezone_name="Australia/Melbourne",
            frequency_per_day=1,
            local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.assertEqual(automation.user_id, self.user.pk)

        now = datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        result = run_research_automation_scheduler(now=now)

        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["queued"], 1)
        run = AutomationRun.objects.get(automation=automation)
        self.assertEqual(run.status, AutomationRunStatus.QUEUED)
        self.assertEqual(run.content_factory_run_id, "discovery-free-1")
        payload = mock_queue.call_args.kwargs["payload"]
        self.assertEqual(payload["domain"], "mlai.au")
        # Free path: no charge or billing record is created.
        self.assertEqual(payload["requested_by_slack_user_id"], "U_WRITER")
        self.assertEqual(payload["user_email"], self.user.email)
        self.assertNotIn("slack_user_id", payload)
        self.assertFalse(ContentFactoryJob.objects.filter(job_id="discovery-free-1").exists())
        self.assertEqual(payload["notification_context"]["channel_type"], "whatsapp")

    @patch("content_factory.vibe_marketing_views._queue_content_factory_run")
    def test_scheduler_free_domain_without_user_fails_before_queue(self, mock_queue):
        # The durable queue requires an attributed user. This also exercises
        # nullable select_related joins under FOR UPDATE on Postgres.
        create_or_update_research_automation(
            domain="mlai.au",
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61401099433",
            user=None,
            local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE,
        )
        result = run_research_automation_scheduler(
            now=datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        )
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["queued"], 0)
        self.assertIn("billing_identity_missing", AutomationRun.objects.get().last_error)
        mock_queue.assert_not_called()

    @patch("content_factory.vibe_marketing_views._queue_content_factory_run")
    def test_paying_domain_without_billing_identity_fails(self, mock_queue):
        # Paying domain + a channel with no Slack-linked user => no wallet owner.
        # Fail fast with a clear reason instead of letting content-factory return
        # an opaque ROO_POINTS_UNAVAILABLE. This is the theproductbus.com case.
        automation = create_or_update_research_automation(
            domain="automation.example.com",
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61466255612",
            user=None,
            timezone_name="Australia/Melbourne",
            frequency_per_day=1,
            local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE,
        )

        now = datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        result = run_research_automation_scheduler(now=now)

        self.assertEqual(result["queued"], 0)
        self.assertEqual(result["failed"], 1)
        mock_queue.assert_not_called()
        run = AutomationRun.objects.get(automation=automation)
        self.assertEqual(run.status, AutomationRunStatus.FAILED)
        self.assertIn("billing_identity_missing", run.last_error)

    @patch(
        "integrations.services.research_automations.charge_content_factory_topic_generation_for_user",
        side_effect=InsufficientRooPointsError({"message": "This user does not have enough Roo points."}),
    )
    @patch("content_factory.vibe_marketing_views._queue_content_factory_run")
    def test_paying_domain_insufficient_points_fails(self, mock_queue, _mock_charge):
        automation = create_or_update_research_automation(
            domain="automation.example.com",
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61466255612",
            user=self.user,
            timezone_name="Australia/Melbourne",
            frequency_per_day=1,
            local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE,
        )

        now = datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        result = run_research_automation_scheduler(now=now)

        self.assertEqual(result["queued"], 0)
        self.assertEqual(result["failed"], 1)
        # Charge rejects before dispatching discovery; no CF request is made.
        mock_queue.assert_not_called()
        run = AutomationRun.objects.get(automation=automation)
        self.assertEqual(run.status, AutomationRunStatus.FAILED)
        self.assertIn("insufficient_roo_points", run.last_error)

    def test_watchdog_fails_stuck_machine_waiting_runs_only(self):
        # A dropped content-factory callback strands a run in QUEUED/GENERATING
        # forever (this happened in prod when the web container was recreated
        # mid-flight). The watchdog fails those, but leaves user-waiting states
        # (a founder may approve a topic hours later) and fresh in-flight runs.
        automation = create_or_update_research_automation(
            domain="mlai.au",
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61401099433",
            user=None,
            timezone_name="Australia/Melbourne",
            frequency_per_day=1,
            local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE,
        )
        now = datetime(2026, 3, 23, 12, 0, tzinfo=dt_timezone.utc)
        stale = now - timedelta(seconds=STUCK_RUN_TIMEOUT_SECONDS + 60)
        fresh = now - timedelta(seconds=60)

        def _make_run(status, updated_at, slot):
            run = AutomationRun.objects.create(
                automation=automation,
                scheduled_for_at=stale,
                local_date=stale.date(),
                slot_index=slot,
                status=status,
                idempotency_key=f"watchdog:{slot}",
            )
            # updated_at is auto_now; .update() bypasses it to backdate the row.
            AutomationRun.objects.filter(pk=run.pk).update(updated_at=updated_at)
            return run

        stuck_queued = _make_run(AutomationRunStatus.QUEUED, stale, 1)
        stuck_generating = _make_run(AutomationRunStatus.GENERATING, stale, 2)
        fresh_queued = _make_run(AutomationRunStatus.QUEUED, fresh, 3)
        user_waiting = _make_run(AutomationRunStatus.TOPIC_SELECTION_SENT, stale, 4)

        failed_count = fail_stuck_automation_runs(now=now)

        self.assertEqual(failed_count, 2)
        for run in (stuck_queued, stuck_generating, fresh_queued, user_waiting):
            run.refresh_from_db()
        self.assertEqual(stuck_queued.status, AutomationRunStatus.FAILED)
        self.assertIn("content_factory_timeout", stuck_queued.last_error)
        self.assertEqual(stuck_generating.status, AutomationRunStatus.FAILED)
        self.assertEqual(fresh_queued.status, AutomationRunStatus.QUEUED)
        self.assertEqual(user_waiting.status, AutomationRunStatus.TOPIC_SELECTION_SENT)


@override_settings(
    DEFAULT_BACKEND_URL="https://api.test",
    RESEND_API_KEY="resend-key",
    RESEND_FROM_EMAIL="Roo <roo@example.com>",
    CUSTOMERIO_API_KEY="",
    FOUNDER_TOOLS_URL="https://app.test",
)
class ResearchAutomationCallbackTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.api_key = "test-roo-key"
        self.client.credentials(HTTP_X_API_KEY=self.api_key)
        self.override = override_settings(ROO_API_KEY=self.api_key, INTERNAL_API_KEY=self.api_key)
        self.override.enable()
        self.org = Organization.objects.create(
            name="Callback Co",
            domain="callback.example.com",
            competitors=["competitor.example.com"],
            seed_keywords=["callback keyword"],
        )
        self.user = User.objects.create_user(email="writer@example.com")
        self.automation = create_or_update_research_automation(
            domain="callback.example.com",
            channel_type=NotificationChannelType.EMAIL,
            route_id="writer@example.com",
            user=self.user,
            timezone_name="Australia/Melbourne",
            frequency_per_day=1,
            local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.run = AutomationRun.objects.create(
            automation=self.automation,
            scheduled_for_at=datetime(2026, 3, 23, 21, 0, tzinfo=dt_timezone.utc),
            local_date=datetime(2026, 3, 24, tzinfo=dt_timezone.utc).date(),
            slot_index=0,
            status=AutomationRunStatus.QUEUED,
            content_factory_run_id="discovery-run-1",
            idempotency_key="research-automation:test:2026-03-24:0",
            request_payload={
                "domain": "callback.example.com",
                "user_email": "writer@example.com",
                "notification_context": {},
            },
        )

    def tearDown(self):
        self.override.disable()

    @override_settings(DAILY_RESEARCH_EMAIL_TOPICS_ENABLED=True)
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_topic_selection_callback_emails_daily_topics_when_founder_chose_email(self, mock_post):
        mock_post.return_value = _Response(200, {"id": "email-1"})
        response = self.client.post(
            reverse("content_factory_callback"),
            {
                "event_type": "topic_selection",
                "job_id": "discovery-run-1",
                "domain": "callback.example.com",
                "notification_context": notification_context_for_run(self.run),
                "selection": {
                    "selected_keyword": "automation ideas",
                    "options": [{"keyword": "automation ideas", "suggested_title": "Automation Ideas"}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        delivery = NotificationDelivery.objects.get(automation_run=self.run, event_type="topic_selection")
        self.assertEqual(delivery.status, NotificationDeliveryStatus.SENT)
        mock_post.assert_called_once()
        self.assertIn("Automation Ideas", str(mock_post.call_args))

    @override_settings(DAILY_RESEARCH_EMAIL_TOPICS_ENABLED=False)
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_topic_selection_callback_saves_options_without_email(self, mock_post):
        mock_post.return_value = _Response(200, {"id": "email-1"})

        response = self.client.post(
            reverse("content_factory_callback"),
            {
                "event_type": "topic_selection",
                "job_id": "discovery-run-1",
                "domain": "callback.example.com",
                "notification_context": notification_context_for_run(self.run),
                "selection": {
                    "selected_keyword": "automation ideas",
                    "options": [
                        {
                            "keyword": "automation ideas",
                            "suggested_title": "Automation Ideas",
                            "opportunity_index": 91,
                        }
                    ],
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AutomationRunStatus.TOPIC_SELECTION_SENT)
        self.assertFalse(NotificationDelivery.objects.filter(automation_run=self.run, event_type="topic_selection").exists())
        self.assertTrue(self.run.callback_payload["selection"]["options"])
        job = ContentFactoryJob.objects.get(job_id="discovery-run-1")
        self.assertEqual(job.request_meta["notification_context"]["automation_run_id"], str(self.run.id))
        self.assertEqual(job.request_meta["user_email"], "writer@example.com")
        mock_post.assert_not_called()

    def test_a_paid_research_without_any_topic_ends_its_run(self):
        ContentFactoryJob.objects.create(
            job_id="discovery-run-1", domain="callback.example.com", slack_user_id="", status="queued",
            request_meta={"roo_points_action": "content_island_topic_generation"},
        )

        response = self.client.post(
            reverse("content_factory_callback"),
            {"event_type": "topic_selection", "job_id": "discovery-run-1", "domain": "callback.example.com",
             "notification_context": notification_context_for_run(self.run), "selection": {"options": []}},
            format="json",
        )

        self.assertEqual((response.status_code, response.data["error_code"]), (200, "EMPTY_RESEARCH_RESULT"))
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AutomationRunStatus.FAILED)
        self.assertEqual(self.run.last_error, "Research completed without usable topic options.")

    @patch("integrations.services.notification_adapters.http_client.post")
    def test_a_written_article_is_told_in_the_letters_own_way(self, mock_post):
        mock_post.return_value = _Response(200, {"id": "email-3"})
        payload = {
            "event_type": "content_ready", "event_id": "article-ready-1", "job_id": "article-run-2",
            "domain": "callback.example.com", "title": "First Topic",
            "publish_pr_url": "/api/runs/article-run-2/publish-pr",
            "notification_context": notification_context_for_run(self.run),
        }

        response = self.client.post(reverse("content_factory_callback"), payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        letter = mock_post.call_args.kwargs["json"]
        self.assertEqual(letter["subject"], "Article ready for callback.example.com")
        self.assertEqual(letter["text"], "First Topic is ready for callback.example.com.\n"
                                         "Read and edit it: https://app.test/founder-tools/marketing/runs/article-run-2")
        self.assertIn("Read and edit it", letter["html"])
        self.run.refresh_from_db()
        self.assertEqual((self.run.status, self.run.article_content_factory_run_id),
                         (AutomationRunStatus.COMPLETED, "article-run-2"))
        self.assertEqual(ContentFactoryJob.objects.get(job_id="article-run-2").status, "completed")
        # The writer says it once more, and also under another name: still one letter.
        self.client.post(reverse("content_factory_callback"), payload, format="json")
        self.client.post(reverse("content_factory_callback"), {**payload, "event_id": "article-ready-2"}, format="json")
        mock_post.assert_called_once()

    @override_settings(TWILIO_ACCOUNT_SID="ACtest", TWILIO_AUTH_TOKEN="test-token",
                       TWILIO_WHATSAPP_FROM="+61400000000",
                       TWILIO_WHATSAPP_TOPIC_CONTENT_SID="HXtopic")
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_whatsapp_callback_accepts_null_slack_route_and_replay_is_idempotent(self, mock_post):
        channel = self.automation.notification_channel
        channel.channel_type = NotificationChannelType.WHATSAPP
        channel.route_id = "+61400000001"
        channel.save(update_fields=["channel_type", "route_id"])
        mock_post.return_value = _Response(201, {"sid": "SMtest"})
        payload = {
            "event_type": "topic_selection", "event_id": "whatsapp-null-route",
            "job_id": self.run.content_factory_run_id, "domain": self.org.domain,
            "slack_user_id": None,
            "notification_context": notification_context_for_run(self.run),
            "selection": {"selected_keyword": "automation ideas", "options": [
                {"keyword": "automation ideas", "suggested_title": "Automation Ideas"}
            ]},
        }
        first = self.client.post(reverse("content_factory_callback"), payload, format="json")
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AutomationRunStatus.TOPIC_SELECTION_SENT)
        self.assertEqual(ContentFactoryJob.objects.get(job_id=self.run.content_factory_run_id).slack_user_id, "")
        delivery = NotificationDelivery.objects.get(automation_run=self.run, channel=channel)
        self.assertEqual(delivery.status, NotificationDeliveryStatus.SENT)
        self.assertEqual(delivery.provider_message_id, "SMtest")
        replay = self.client.post(reverse("content_factory_callback"), payload, format="json")
        self.assertEqual(replay.status_code, status.HTTP_200_OK)
        self.assertEqual(replay.data["status"], "duplicate")
        self.assertEqual(mock_post.call_count, 1)


@override_settings(
    TWILIO_AUTH_TOKEN="twilio-auth-token",
    DEFAULT_BACKEND_URL="https://api.test",
    COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test",
)
class WhatsAppAutomationWebhookTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.made = make_new_journey_org("wa.example.com")
        self.org = self.made.organization
        self.channel = NotificationChannel.objects.create(
            organization=self.org,
            user=self.made.owner,
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61400000000",
            consent_state=NotificationConsentState.ACTIVE,
        )

    def _post_message(self, body_text, sender="61400000000", extra_params=None):
        params = {
            "MessageSid": "SM-inbound-1",
            "From": f"whatsapp:+{sender}",
            "WaId": sender,
            "Body": body_text,
        }
        params.update(extra_params or {})
        # Twilio signs the configured URL plus form params in key-sorted order.
        signed = "https://api.test" + reverse("content_factory_whatsapp_webhook")
        signed += "".join(key + params[key] for key in sorted(params))
        signature = base64.b64encode(
            hmac.new(b"twilio-auth-token", signed.encode(), hashlib.sha1).digest()
        ).decode()
        return self.client.post(
            reverse("content_factory_whatsapp_webhook"),
            data=params,
            HTTP_X_TWILIO_SIGNATURE=signature,
        )

    def test_stop_reply_opts_out_channel_with_signature_verification(self):
        response = self._post_message("STOP")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.consent_state, NotificationConsentState.OPTED_OUT)

    def test_bad_signature_rejected(self):
        response = self.client.post(
            reverse("content_factory_whatsapp_webhook"),
            data={"From": "whatsapp:+61400000000", "WaId": "61400000000", "Body": "STOP"},
            HTTP_X_TWILIO_SIGNATURE="not-a-real-signature",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.consent_state, NotificationConsentState.ACTIVE)

    def test_stop_pauses_automation_when_last_active_channel(self):
        automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=self.channel,
            status=ResearchAutomationStatus.ACTIVE,
        )
        config, _ = OrganizationContentConfig.objects.get_or_create(organization=self.org)
        config.daily_discovery_enabled = True
        config.save(update_fields=["daily_discovery_enabled"])

        response = self._post_message("STOP")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        automation.refresh_from_db()
        self.assertEqual(automation.status, ResearchAutomationStatus.PAUSED)
        config.refresh_from_db()
        self.assertFalse(config.daily_discovery_enabled)

    def _automation_with_pending_run(self):
        automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=self.channel,
            status=ResearchAutomationStatus.ACTIVE,
        )
        return AutomationRun.objects.create(
            automation=automation,
            scheduled_for_at=timezone.now(),
            local_date=timezone.now().date(),
            slot_index=0,
            status=AutomationRunStatus.TOPIC_SELECTION_SENT,
            content_factory_run_id="discovery-run-9",
            idempotency_key="research-automation:webhook:0",
            callback_payload={
                "job_id": "discovery-run-9",
                "domain": "wa.example.com",
                "selection": {
                    "options": [
                        {"keyword": "first topic", "suggested_title": "First Topic"},
                        {"keyword": "second topic", "suggested_title": "Second Topic"},
                    ]
                },
            },
        )

    @patch("integrations.services.notification_adapters.send_whatsapp_text", return_value=(True, "wamid", {}))
    @patch("founder_articles.runs.start_for", return_value=_started("article-run-9"))
    def test_a_number_starts_that_topic_once(self, start, mock_send_text):
        run = self._automation_with_pending_run()

        response = self._post_message("2")

        self.assertEqual((response.status_code, response.data["approved"]), (status.HTTP_200_OK, 1))
        run.refresh_from_db()
        self.assertEqual((run.article_content_factory_run_id, run.status), ("article-run-9", AutomationRunStatus.GENERATING))
        context, user, wish = start.call_args.args
        self.assertEqual((context.organization, user), (self.org, self.made.owner))
        self.assertEqual((wish["customTitle"], wish["targetKeyword"]), ("Second Topic", "second topic"))
        self.assertIn("Second Topic", mock_send_text.call_args.args[1])

        # The same number again finds no topics that wait. It is only answered.
        self.assertEqual(self._post_message("2").data["approved"], 0)
        start.assert_called_once()

    @patch("integrations.services.notification_adapters.send_whatsapp_text", return_value=(True, "SM-out", {}))
    @patch("founder_articles.runs.start_for", return_value=_started("article-run-10"))
    def test_a_tap_on_a_topics_button_counts_by_its_number(self, start, _mock_send_text):
        run = self._automation_with_pending_run()

        # A quick-reply tap sends the visible title as Body and the button's id
        # as ButtonPayload, which wins over the title.
        response = self._post_message("Topic 2", extra_params={"ButtonPayload": "2", "ButtonText": "Topic 2"})

        self.assertEqual((response.status_code, response.data["approved"]), (status.HTTP_200_OK, 1))
        run.refresh_from_db()
        self.assertEqual(run.article_content_factory_run_id, "article-run-10")
        self.assertEqual(start.call_args.args[2]["targetKeyword"], "second topic")

    @patch("integrations.services.notification_adapters.send_whatsapp_text", return_value=(True, "wamid", {}))
    @patch("founder_articles.runs.start_for", return_value=Response({"detail": "You need 4 more points."}, status=400))
    def test_a_topic_that_cannot_start_is_answered_with_why_and_where_to_go(self, _start, mock_send_text):
        run = self._automation_with_pending_run()

        response = self._post_message("1")

        self.assertEqual((response.data["approved"], response.data["replied"]), (0, 1))
        self.assertEqual(
            mock_send_text.call_args.args[1],
            "Option 1 isn't started yet. You need 4 more points. "
            f"https://chat.example.test/my-startup/articles?company_id={self.made.company.pk}")
        run.refresh_from_db()
        self.assertEqual((run.status, run.article_content_factory_run_id), (AutomationRunStatus.TOPIC_SELECTION_SENT, ""))

    @patch("integrations.services.notification_adapters.send_whatsapp_text", return_value=(True, "wamid", {}))
    def test_numeric_reply_without_pending_run_gets_polite_reply(self, mock_send_text):
        response = self._post_message("1")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["approved"], 0)
        self.assertEqual(response.data["replied"], 1)
        self.assertIn("no topic selection waiting", mock_send_text.call_args.args[1])

    @patch("integrations.services.notification_adapters.send_whatsapp_text", return_value=(True, "wamid", {}))
    def test_non_command_text_from_known_sender_gets_help_reply(self, mock_send_text):
        response = self._post_message("hello?")

        self.assertEqual(response.data["replied"], 1)
        self.assertIn("Reply 1-3", mock_send_text.call_args.args[1])

    @patch("integrations.services.notification_adapters.send_whatsapp_text")
    def test_unknown_sender_gets_no_reply(self, mock_send_text):
        response = self._post_message("1", sender="61499999999")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["replied"], 0)
        mock_send_text.assert_not_called()


@override_settings(
    DEFAULT_BACKEND_URL="https://api.test",
    RESEND_API_KEY="resend-key",
    CUSTOMERIO_API_KEY="",
    TWILIO_ACCOUNT_SID="AC-test",
    TWILIO_AUTH_TOKEN="twilio-auth-token",
    TWILIO_WHATSAPP_FROM="+61480000000",
    TWILIO_WHATSAPP_TOPIC_CONTENT_SID="HX-topic",
    TWILIO_WHATSAPP_REVIEW_CONTENT_SID="HX-review",
    FOUNDER_TOOLS_URL="https://app.test",
)
class FanOutDeliveryTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="FanOut Co", domain="fanout.example.com")
        self.user = User.objects.create_user(email="writer@example.com")
        self.slack = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.SLACK,
            route_id="U123",
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.email = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.EMAIL,
            route_id="writer@example.com",
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.whatsapp = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61400000000",
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=self.slack,
            status=ResearchAutomationStatus.ACTIVE,
        )
        self.run = AutomationRun.objects.create(
            automation=self.automation,
            scheduled_for_at=timezone.now(),
            local_date=timezone.now().date(),
            slot_index=0,
            status=AutomationRunStatus.QUEUED,
            idempotency_key="research-automation:fanout:0",
        )
        self.callback_data = {
            "event_type": "topic_selection",
            "job_id": "discovery-run-5",
            "domain": "fanout.example.com",
            "notification_context": notification_context_for_run(self.run),
            "selection": {
                "options": [
                    {"keyword": "topic one", "suggested_title": "Topic One"},
                    {"keyword": "topic two", "suggested_title": "Topic Two"},
                    {"keyword": "topic three", "suggested_title": "Topic Three"},
                ]
            },
        }

    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "1.0"))
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_topic_selection_fans_out_to_opted_in_email_whatsapp_and_slack(self, mock_post, mock_dm):
        mock_post.return_value = _Response(200, {"id": "email-1", "sid": "SM-1"})

        deliveries = send_topic_selection(self.callback_data)

        self.assertEqual(len(deliveries), 3)
        keys = {delivery.idempotency_key for delivery in deliveries}
        self.assertEqual(
            keys,
            {
                f"{self.run.id}:{self.slack.id}:topic_selection",
                f"{self.run.id}:{self.email.id}:topic_selection",
                f"{self.run.id}:{self.whatsapp.id}:topic_selection",
            },
        )
        self.assertTrue(all(d.status == NotificationDeliveryStatus.SENT for d in deliveries))
        mock_dm.assert_called_once()

        urls = [call.args[0] for call in mock_post.call_args_list]
        self.assertEqual(sum("resend.com" in url for url in urls), 1)
        whatsapp_calls = [
            call for call in mock_post.call_args_list if "api.twilio.com" in call.args[0]
        ]
        self.assertEqual(len(whatsapp_calls), 1)
        self.assertEqual(whatsapp_calls[0].kwargs["auth"], ("AC-test", "twilio-auth-token"))
        payload = whatsapp_calls[0].kwargs["data"]
        self.assertEqual(payload["From"], "whatsapp:+61480000000")
        self.assertEqual(payload["To"], "whatsapp:+61400000000")
        self.assertEqual(payload["ContentSid"], "HX-topic")
        variables = json.loads(payload["ContentVariables"])
        self.assertEqual(
            variables,
            {"1": "fanout.example.com", "2": "Topic One", "3": "Topic Two", "4": "Topic Three"},
        )

        # Re-delivering the same callback sends nothing new.
        repeat = send_topic_selection(self.callback_data)
        self.assertEqual(len(repeat), 3)
        self.assertEqual(mock_dm.call_count, 1)
        self.assertEqual(len(mock_post.call_args_list), 2)

    @override_settings(DAILY_RESEARCH_EMAIL_TOPICS_ENABLED=False)
    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "1.0"))
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_email_topics_kill_switch_keeps_whatsapp_and_slack_only(self, mock_post, mock_dm):
        mock_post.return_value = _Response(200, {"id": "email-1", "sid": "SM-1"})
        deliveries = send_topic_selection(self.callback_data)
        self.assertEqual({d.channel_id for d in deliveries}, {self.slack.id, self.whatsapp.id})
        self.assertFalse(any("resend.com" in call.args[0] for call in mock_post.call_args_list))

    def _ready(self, **data):
        return {
            "event_type": "content_ready",
            "job_id": "article-run-7",
            "domain": "fanout.example.com",
            "title": "Investment readiness for founders",
            "notification_context": notification_context_for_run(self.run),
            **data,
        }

    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "2.0"))
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_a_written_article_is_told_once_on_every_channel(self, mock_post, mock_dm):
        mock_post.return_value = _Response(200, {"id": "email-ready", "sid": "SM-ready"})

        deliveries = send_content_ready(self._ready())

        self.assertEqual({delivery.channel_id for delivery in deliveries}, {self.slack.id, self.email.id, self.whatsapp.id})
        self.assertTrue(all(delivery.status == NotificationDeliveryStatus.SENT for delivery in deliveries))
        url = "https://app.test/founder-tools/marketing/runs/article-run-7"
        words = f"Investment readiness for founders is ready for fanout.example.com.\nRead and edit it: {url}"
        self.assertEqual(mock_dm.call_args.args, ("U123", words))
        email = next(call for call in mock_post.call_args_list if "resend.com" in call.args[0]).kwargs["json"]
        self.assertEqual((email["subject"], email["text"]), ("Article ready for fanout.example.com", words))
        self.assertIn(url, email["html"])
        whatsapp = next(call for call in mock_post.call_args_list if "api.twilio.com" in call.args[0]).kwargs["data"]
        self.assertEqual(whatsapp["ContentSid"], "HX-review")
        self.assertEqual(json.loads(whatsapp["ContentVariables"]),
                         {"1": "Investment readiness for founders", "2": "fanout.example.com", "3": url})

        send_content_ready(self._ready())
        self.assertEqual((mock_dm.call_count, mock_post.call_count), (1, 2))

    @override_settings(TWILIO_WHATSAPP_REVIEW_CONTENT_SID="")
    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "3.0"))
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_a_plain_whatsapp_message_says_how_to_stop_them(self, mock_post, _mock_dm):
        mock_post.return_value = _Response(200, {"id": "email-ready", "sid": "SM-ready"})

        send_content_ready(self._ready())

        whatsapp = next(call for call in mock_post.call_args_list if "api.twilio.com" in call.args[0]).kwargs["data"]
        self.assertEqual(whatsapp["Body"],
                         "Investment readiness for founders is ready for fanout.example.com.\n"
                         "Read and edit it: https://app.test/founder-tools/marketing/runs/article-run-7"
                         "\n\nReply STOP to opt out.")

    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "4.0"))
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_an_article_that_comes_after_we_gave_up_on_it_still_counts(self, mock_post, _mock_dm):
        """We had marked it as failed after three hours. The letter also keeps the article it asked for."""
        mock_post.return_value = _Response(200, {"id": "email-ready", "sid": "SM-ready"})
        self.run.article_content_factory_run_id = "article-asked-for"
        self.run.status = AutomationRunStatus.FAILED
        self.run.last_error = "content_factory_timeout: no terminal callback within the timeout window"
        self.run.save(update_fields=["article_content_factory_run_id", "status", "last_error"])

        self.assertEqual(len(send_content_ready(self._ready())), 3)

        self.run.refresh_from_db()
        self.assertEqual((self.run.status, self.run.last_error, self.run.article_content_factory_run_id),
                         (AutomationRunStatus.COMPLETED, "", "article-asked-for"))

    @patch("integrations.services.notification_adapters.SlackService.send_dm")
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_an_article_that_no_letter_asked_for_is_not_told_here(self, mock_post, mock_dm):
        for context in (None, {}, {"automation_run_id": "11111111-1111-4111-8111-111111111111"}):
            with self.subTest(context=context):
                self.assertEqual(send_content_ready(self._ready(notification_context=context)), [])
        self.assertFalse(NotificationDelivery.objects.exists())
        mock_post.assert_not_called()
        mock_dm.assert_not_called()

    @override_settings(CUSTOMERIO_API_KEY="cio-key", CUSTOMERIO_TOPIC_TEMPLATE_ID="")
    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "1.0"))
    @patch("integrations.services.notification_adapters._customerio_client")
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_topic_email_routes_via_customerio_when_configured(self, mock_post, mock_cio, mock_dm):
        from unittest.mock import MagicMock

        mock_post.return_value = _Response(200, {"sid": "SM-1"})
        client = MagicMock()
        client.send_email.return_value = {"delivery_id": "dl-9"}
        mock_cio.return_value = client
        self.email.user = self.user
        self.email.save(update_fields=["user"])

        deliveries = send_topic_selection(self.callback_data)

        self.assertTrue(any(d.channel_id == self.email.id for d in deliveries))
        client.send_email.assert_called_once()
        self.assertFalse(any("resend.com" in call.args[0] for call in mock_post.call_args_list))

    @override_settings(CUSTOMERIO_API_KEY="cio-key", CUSTOMERIO_TOPIC_TEMPLATE_ID="tmpl-77")
    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "1.0"))
    @patch("integrations.services.notification_adapters._customerio_client")
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_topic_email_renders_through_customerio_template(self, mock_post, mock_cio, mock_dm):
        from unittest.mock import MagicMock

        mock_post.return_value = _Response(200, {"sid": "SM-1"})
        client = MagicMock()
        client.send_email.return_value = {"delivery_id": "dl-template"}
        mock_cio.return_value = client
        self.email.user = self.user
        self.email.save(update_fields=["user"])
        self.callback_data["selection"]["options"][0].update(
            {
                "trend_source_label": "Google Trends interest",
                "trend_period_label": "past 30 days",
                "trend_summary": "Google Trends interest over the past 30 days is rising.",
                "trend_percent": 24,
                "chart_url": "https://storage.example.test/topic-one.png",
                "chart_alt": "Demand trend for Topic One, up 24%.",
            }
        )
        self.callback_data["selection"]["options"][1]["chart_url"] = "javascript:alert(1)"

        deliveries = send_topic_selection(self.callback_data)

        self.assertTrue(any(d.channel_id == self.email.id for d in deliveries))
        client.send_email.assert_called_once()
        message_data = _topic_email_message_data(self.run, self.callback_data, self.email)
        self.assertEqual(message_data["domain"], "fanout.example.com")
        topics = message_data["topics"]
        self.assertEqual(len(topics), 3)
        self.assertEqual(topics[0]["display_title"], "Topic One")
        self.assertEqual(topics[0]["rank"], 1)
        self.assertEqual(topics[0]["chart_url"], "https://storage.example.test/topic-one.png")
        self.assertEqual(topics[0]["chart_alt"], "Demand trend for Topic One, up 24%.")
        self.assertEqual(topics[0]["trend_period_label"], "past 30 days")
        self.assertEqual(topics[0]["trend_percent"], 24)
        self.assertEqual(topics[1]["chart_url"], "")
        # Each topic carries its own signed, scanner-safe confirmation URL.
        self.assertIn("token=", topics[0]["confirm_url"])
        self.assertNotEqual(topics[0]["confirm_url"], topics[1]["confirm_url"])
        first_token = parse_qs(urlparse(topics[0]["confirm_url"]).query)["token"][0]
        payload = signing.loads(first_token, salt=AUTOMATION_ACTION_SALT)
        self.assertTrue(payload["confirmation_required"])
        unsubscribe_token = parse_qs(urlparse(message_data["unsubscribe_url"]).query)["token"][0]
        unsubscribe_payload = signing.loads(unsubscribe_token, salt=AUTOMATION_ACTION_SALT)
        self.assertTrue(unsubscribe_payload["confirmation_required"])

    @override_settings(CONTENT_AUTOMATION_EMAIL_ACTION_MAX_AGE_SECONDS=-1)
    def test_email_action_uses_shorter_expiry_window(self):
        self.run.callback_payload = self.callback_data
        self.run.save(update_fields=["callback_payload"])
        action_url = build_action_url(
            self.run,
            "approve_topic",
            option_index=0,
            confirmation_required=True,
        )
        token = parse_qs(urlparse(action_url).query)["token"][0]

        response = APIClient().get(
            reverse("content_factory_automation_action"),
            {"token": token},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"], "Invalid or expired action token")

    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "1.0"))
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_opted_out_channel_is_skipped(self, mock_post, mock_dm):
        mock_post.return_value = _Response(200, {"id": "email-1", "sid": "SM-1"})
        self.whatsapp.consent_state = NotificationConsentState.OPTED_OUT
        self.whatsapp.save(update_fields=["consent_state"])

        deliveries = send_topic_selection(self.callback_data)

        # Slack and email still receive topics; the opted-out WhatsApp does not.
        self.assertEqual({d.channel_id for d in deliveries}, {self.slack.id, self.email.id})
        self.assertFalse(
            NotificationDelivery.objects.filter(channel=self.whatsapp).exists()
        )

    @patch("integrations.services.notification_adapters.SlackService.send_dm", return_value=(True, "1.0"))
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_per_channel_unsubscribe_only_opts_out_that_channel(self, mock_post, mock_dm):
        mock_post.return_value = _Response(200, {"id": "email-1", "sid": "SM-1"})
        send_topic_selection(self.callback_data)

        client = APIClient()
        token = parse_qs(
            urlparse(build_action_url(self.run, "unsubscribe", channel_id=str(self.email.id))).query
        )["token"][0]
        response = client.get(reverse("content_factory_automation_action"), {"token": token})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.email.refresh_from_db()
        self.slack.refresh_from_db()
        self.assertEqual(self.email.consent_state, NotificationConsentState.OPTED_OUT)
        self.assertEqual(self.slack.consent_state, NotificationConsentState.ACTIVE)
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.ACTIVE)

        # Legacy token without channel_id targets the primary channel; once the
        # last two channels go, the automation pauses.
        legacy_token = parse_qs(urlparse(build_action_url(self.run, "unsubscribe")).query)["token"][0]
        client.get(reverse("content_factory_automation_action"), {"token": legacy_token})
        self.slack.refresh_from_db()
        self.assertEqual(self.slack.consent_state, NotificationConsentState.OPTED_OUT)
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.ACTIVE)

        whatsapp_token = parse_qs(
            urlparse(build_action_url(self.run, "unsubscribe", channel_id=str(self.whatsapp.id))).query
        )["token"][0]
        client.get(reverse("content_factory_automation_action"), {"token": whatsapp_token})
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.PAUSED)


@override_settings(
    DEFAULT_BACKEND_URL="https://api.test",
    FOUNDER_TOOLS_URL="https://app.test",
    COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test",
    ARTICLES_FREE_FIRST_ARTICLE_ENABLED=False,
)
class TopicPressTests(TestCase):
    """A topic pressed in a daily research letter is written the way the Articles page has it written."""

    ARTICLES = "https://chat.example.test/my-startup/articles"

    def setUp(self):
        self.client = APIClient()
        self.made = make_new_journey_org("press.example.com")
        self.automation = create_or_update_research_automation(
            domain="press.example.com", channel_type=NotificationChannelType.EMAIL, route_id=self.made.owner.email,
            user=self.made.owner, timezone_name="Australia/Melbourne", frequency_per_day=1, local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE)
        self.run = AutomationRun.objects.create(
            automation=self.automation, scheduled_for_at=timezone.now(), local_date=timezone.now().date(), slot_index=0,
            status=AutomationRunStatus.TOPIC_SELECTION_SENT, content_factory_run_id="discovery-run-5",
            idempotency_key="research-automation:press:0",
            callback_payload={"job_id": "discovery-run-5", "domain": "press.example.com", "selection": {"options": [
                {"keyword": "topic one", "suggested_title": "Topic One"},
                {"keyword": "team workflows", "suggested_title": "A fresh workflow guide"},
            ]}})
        self.in_chat = f"{self.ARTICLES}?company_id={self.made.company.pk}"

    def token(self, *, option=1, asks=True):
        address = build_action_url(self.run, "approve_topic", option_index=option, confirmation_required=asks)
        return {"token": parse_qs(urlparse(address).query)["token"][0]}

    def open(self, **which):
        return self.client.get(reverse("content_factory_automation_action"), self.token(**which))

    def press(self, **which):
        return self.client.post(reverse("content_factory_automation_action"), self.token(**which))

    def saved(self):
        self.run.refresh_from_db()
        return self.run.status, self.run.article_content_factory_run_id, self.run.selected_topic.get("keyword")

    def starts(self, *answers):
        return self.enterContext(patch("founder_articles.runs.start_for", side_effect=answers or [_started("article-run-22")]))

    def test_the_page_behind_an_email_asks_first_and_one_press_starts_it_once(self):
        start = self.starts()
        page = self.open()
        self.assertContains(page, "Start writing this article?")
        self.assertContains(page, "A fresh workflow guide")
        self.assertContains(page, "It uses 12 points.")
        start.assert_not_called()

        answer = self.press()

        self.assertEqual((answer.status_code, answer["Location"]),
                         (status.HTTP_302_FOUND, "https://app.test/founder-tools/marketing/runs/article-run-22"))
        self.assertEqual(self.saved(), (AutomationRunStatus.GENERATING, "article-run-22", "team workflows"))
        context, user, wish = start.call_args.args
        self.assertEqual((context.organization, context.company, user), (self.made.organization, self.made.company, self.made.owner))
        self.assertEqual(wish, {"clientRequestId": f"daily-topic:{self.run.pk}:1:12", "expectedCostPoints": 12, "costConfirmed": True,
                                "customTitle": "A fresh workflow guide", "targetKeyword": "team workflows"})
        self.assertEqual(start.call_args.kwargs, {"notification_context": notification_context_for_run(self.run)})

        # Pressed again, also for the other topic, it leads to the same article.
        for option in (1, 0):
            self.assertEqual(self.press(option=option)["Location"], answer["Location"])
        self.assertNotContains(self.open(), "points.")
        start.assert_called_once()

    def test_a_press_in_slack_starts_it_without_another_page(self):
        self.starts()
        answer = self.open(option=0, asks=False)
        self.assertEqual((answer.status_code, answer["Location"]),
                         (status.HTTP_302_FOUND, "https://app.test/founder-tools/marketing/runs/article-run-22"))
        self.assertEqual(self.saved(), (AutomationRunStatus.GENERATING, "article-run-22", "topic one"))

    def test_an_article_that_cannot_start_leads_to_the_articles_page_and_can_be_pressed_again(self):
        start = self.starts(Response({"detail": "This topic has already been written about."}, status=400),
                            RuntimeError("no answer"), _started("article-run-23"))
        waiting = (AutomationRunStatus.TOPIC_SELECTION_SENT, "", None)
        self.assertEqual(self.press()["Location"], self.in_chat)
        self.assertEqual(self.saved(), waiting)
        with self.assertLogs("integrations.services.notification_adapters", level="ERROR"):
            self.assertEqual(self.press()["Location"], self.in_chat)
        self.assertEqual(self.saved(), waiting)
        self.assertTrue(self.press()["Location"].endswith("/runs/article-run-23"))
        self.assertEqual(start.call_count, 3)

    def test_a_second_press_while_it_is_being_started_starts_nothing(self):
        start = self.starts()
        AutomationRun.objects.filter(pk=self.run.pk).update(status=AutomationRunStatus.GENERATING)
        self.assertEqual(self.press()["Location"], self.in_chat)
        start.assert_not_called()

    def test_somebody_who_may_not_write_for_the_startup_is_led_into_the_app(self):
        start, guest = self.starts(), User.objects.create_user(email="guest@example.com")
        ResearchAutomation.objects.filter(pk=self.automation.pk).update(user=guest)
        NotificationChannel.objects.filter(pk=self.automation.notification_channel_id).update(user=guest)
        page = self.open()
        self.assertContains(page, "A fresh workflow guide")
        self.assertNotContains(page, "points.")
        self.assertEqual(self.press()["Location"], self.ARTICLES)
        self.assertEqual(self.saved(), (AutomationRunStatus.TOPIC_SELECTION_SENT, "", None))
        start.assert_not_called()

    def test_a_topic_that_the_articles_page_has_goes_by_its_name_there(self):
        ContentFactoryRun.objects.create(
            run_id="discovery-run-5", workflow="auto_discovery", status="awaiting_confirmation",
            organization=self.made.organization, domain="press.example.com",
            result={"topic_candidates": [{
                "id": "0", "keyword": "team workflows", "title": "A fresh workflow guide", "volume": 1000, "difficulty": 10,
                "difficulty_source": "dataforseo_labs", "opportunityScore": 100}]})
        start = self.starts(Response({"detail": "You need 4 more points."}, status=400), _started("article-run-24"))
        topic = "topic:run:discovery-run-5:team-workflows"
        self.assertEqual(parse_qs(urlparse(self.press()["Location"]).query),
                         {"company_id": [str(self.made.company.pk)], "topic": [topic]})
        self.press()
        wish = start.call_args.args[2]
        self.assertEqual((wish["topicCandidateId"], wish["sourceRunId"]), (topic, "discovery-run-5"))
        self.assertFalse({"customTitle", "targetKeyword"} & wish.keys())

    def test_a_first_article_is_free_from_a_letter_too(self):
        start = self.starts()
        self.enterContext(patch("content_factory.first_article_entitlement.quote_is_free", return_value=True))
        self.assertContains(self.open(), "This one is free.")
        self.press()
        self.assertEqual(start.call_args.args[2]["expectedCostPoints"], 0)

    def test_what_the_writer_is_asked_for(self):
        """An article kept in MLAI Chat, whose letter also says when it is ready."""
        from content_factory import vibe_marketing_views as views
        queued = self.enterContext(patch.object(views, "_queue_content_factory_run",
                                                return_value=SimpleNamespace(run_id="new-run", status="queued")))
        self.enterContext(patch.object(views, "_charge_roo_points_for_article", return_value=(self.made.owner, None, {}, None)))
        self.enterContext(patch.object(views, "_mark_keyword_in_progress"))

        self.assertTrue(self.press()["Location"].endswith("/runs/new-run"))

        asked = queued.call_args.kwargs["payload"]
        self.assertEqual((asked["saved_article"], asked["delivery_mode"], asked["github_repo"]), (True, "content_only", ""))
        self.assertEqual((asked["topic"], asked["target_keyword"]), ("A fresh workflow guide", "team workflows"))
        self.assertEqual(asked["notification_context"], notification_context_for_run(self.run))


class SchedulerChannelFilterTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Filter Co", domain="filter.example.com")

    def test_runs_fire_when_primary_opted_out_but_other_channel_active(self):
        slack = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.SLACK,
            route_id="U1",
            consent_state=NotificationConsentState.OPTED_OUT,
        )
        NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.EMAIL,
            route_id="writer@example.com",
            consent_state=NotificationConsentState.ACTIVE,
        )
        automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=slack,
            status=ResearchAutomationStatus.ACTIVE,
            timezone="Australia/Melbourne",
            local_send_times=["08:00"],
        )

        now = datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        runs = ensure_due_automation_runs(now=now)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].automation_id, automation.id)

    def test_no_runs_when_no_active_channels(self):
        slack = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.SLACK,
            route_id="U1",
            consent_state=NotificationConsentState.OPTED_OUT,
        )
        ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=slack,
            status=ResearchAutomationStatus.ACTIVE,
            timezone="Australia/Melbourne",
            local_send_times=["08:00"],
        )

        now = datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        self.assertEqual(ensure_due_automation_runs(now=now), [])


class ReminderPerformanceDigestTests(TestCase):
    """The daily reminder leads with the article-performance digest."""

    def setUp(self):
        self.org = Organization.objects.create(
            name="Digest Lead Co", domain="digestlead.example.com"
        )
        self.user = User.objects.create_user(email="digest-writer@example.com")
        self.slack = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.SLACK,
            route_id="U777",
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=self.slack,
            status=ResearchAutomationStatus.ACTIVE,
        )
        self.run = AutomationRun.objects.create(
            automation=self.automation,
            scheduled_for_at=timezone.now(),
            local_date=timezone.now().date(),
            slot_index=0,
            status=AutomationRunStatus.QUEUED,
            idempotency_key="research-automation:digestlead:0",
        )
        self.callback_data = {
            "event_type": "topic_selection",
            "job_id": "discovery-run-9",
            "domain": "digestlead.example.com",
            "notification_context": notification_context_for_run(self.run),
            "selection": {
                "options": [
                    {"keyword": "topic one", "suggested_title": "Topic One"},
                    {"keyword": "topic two", "suggested_title": "Topic Two"},
                    {"keyword": "topic three", "suggested_title": "Topic Three"},
                ]
            },
        }

    def _create_report(self):
        report_date = timezone.localdate()
        return ArticlePerformanceReport.objects.create(
            organization=self.org,
            report_date=report_date,
            window_start=report_date - timedelta(days=7),
            window_end=report_date - timedelta(days=1),
            prior_window_start=report_date - timedelta(days=14),
            prior_window_end=report_date - timedelta(days=8),
            payload={
                "window": {"days": 7},
                "headline": {
                    "humanVisits": 11,
                    "engagedReaderRate": 0.4545,
                    "ctaClickers": 2,
                    "ctaConversionRate": 0.1818,
                    "visitsDelta": 4,
                },
                "articles": [
                    {
                        "title": "Winning Guide",
                        "slug": "winning-guide",
                        "canonicalUrl": "https://digestlead.example.com/articles/winning-guide",
                        "metrics": {
                            "visits": 5,
                            "engaged30Visits": 3,
                            "engagedReaderRate": 0.6,
                            "ctaClickVisits": 2,
                        },
                        "priorVisits": 2,
                        "visitsDelta": 3,
                        "category": "top_performer",
                        "categoryLabel": "Top performer",
                        "reasons": ["Strong landing-to-CTA conversion."],
                    },
                    {
                        "title": "Slipping Page",
                        "slug": "slipping-page",
                        "canonicalUrl": "https://digestlead.example.com/articles/slipping-page",
                        "metrics": {
                            "visits": 4,
                            "engaged30Visits": 0,
                            "engagedReaderRate": 0.0,
                            "ctaClickVisits": 0,
                        },
                        "priorVisits": 9,
                        "visitsDelta": -5,
                        "category": "needs_attention",
                        "categoryLabel": "Needs attention",
                        "reasons": ["Visitors arrive but leave without engaging."],
                    },
                ],
            },
        )

    @patch(
        "integrations.services.notification_adapters.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    def test_slack_reminder_leads_with_performance_then_topics(self, mock_dm):
        self._create_report()

        deliveries = send_topic_selection(self.callback_data)

        self.assertEqual(
            [delivery.status for delivery in deliveries], [NotificationDeliveryStatus.SENT]
        )
        text = mock_dm.call_args.args[1]
        self.assertIn("Article performance for digestlead.example.com", text)
        self.assertIn("Top pages:", text)
        self.assertIn(
            "1. Winning Guide — 5 visits (+3) · 60% engaged · 2 CTA clicks · Top performer",
            text,
        )
        self.assertIn("Needs attention:", text)
        self.assertIn("- Slipping Page — Visitors arrive but leave without engaging.", text)
        self.assertLess(
            text.index("Article performance"),
            text.index("Here are today's top 3 article topics for digestlead.example.com."),
        )

        blocks = mock_dm.call_args.kwargs["blocks"]
        self.assertIn(
            "*Article performance — digestlead.example.com*", blocks[0]["text"]["text"]
        )
        divider_index = next(
            index for index, block in enumerate(blocks) if block["type"] == "divider"
        )
        header_index = next(
            index for index, block in enumerate(blocks) if block["type"] == "header"
        )
        self.assertLess(divider_index, header_index)

    def test_plain_message_without_report_is_unchanged(self):
        message = _plain_topic_message(self.run, self.callback_data)
        self.assertTrue(
            message.startswith("Here are today's top 3 article topics for digestlead.example.com.")
        )

    def test_email_html_places_performance_before_topics(self):
        self._create_report()
        digest = _article_performance_digest(self.run)
        body = _topic_email_html(self.run, self.callback_data, self.slack, digest=digest)
        self.assertIn(
            "<strong>Article performance for digestlead.example.com</strong>", body
        )
        self.assertLess(
            body.index("Article performance"), body.index("Write this one")
        )
        self.assertIn("Needs attention", body)

    def test_email_message_data_carries_analytics_block(self):
        self._create_report()
        digest = _article_performance_digest(self.run)
        message_data = _topic_email_message_data(
            self.run, self.callback_data, self.slack, digest=digest
        )
        analytics = message_data["analytics"]
        self.assertTrue(analytics["available"])
        self.assertEqual(analytics["human_visits"], 11)
        self.assertEqual(analytics["top_pages"][0]["title"], "Winning Guide")
        self.assertEqual(analytics["attention_pages"][0]["title"], "Slipping Page")
        self.assertEqual(
            _topic_email_message_data(self.run, self.callback_data, self.slack)["analytics"],
            {"available": False},
        )

    def test_slack_blocks_without_digest_are_unchanged(self):
        blocks = _topic_slack_blocks(self.run, self.callback_data, self.slack)
        self.assertEqual(blocks[0]["type"], "header")

    @patch(
        "integrations.services.notification_adapters.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    def test_digest_failure_degrades_to_topics_only(self, mock_dm):
        self._create_report()
        with patch(
            "content_analytics.services.report_digest.latest_report_digest",
            side_effect=RuntimeError("analytics database offline"),
        ):
            deliveries = send_topic_selection(self.callback_data)

        self.assertEqual(
            [delivery.status for delivery in deliveries], [NotificationDeliveryStatus.SENT]
        )
        text = mock_dm.call_args.args[1]
        self.assertTrue(
            text.startswith("Here are today's top 3 article topics for digestlead.example.com.")
        )


class WhatsAppAnalyticsTemplateTests(TestCase):
    """ContentSid + variable shape for the analytics-lead WhatsApp template."""

    def setUp(self):
        self.org = Organization.objects.create(
            name="WA Digest Co", domain="wadigest.example.com"
        )
        self.whatsapp = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61400000777",
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=self.whatsapp,
            status=ResearchAutomationStatus.ACTIVE,
        )
        self.run = AutomationRun.objects.create(
            automation=self.automation,
            scheduled_for_at=timezone.now(),
            local_date=timezone.now().date(),
            slot_index=0,
            status=AutomationRunStatus.QUEUED,
            idempotency_key="research-automation:wadigest:0",
        )
        self.callback_data = {
            "event_type": "topic_selection",
            "job_id": "discovery-run-11",
            "domain": "wadigest.example.com",
            "notification_context": notification_context_for_run(self.run),
            "selection": {
                "options": [
                    {"keyword": "topic one", "suggested_title": "Topic One"},
                    {"keyword": "topic two", "suggested_title": "Topic Two"},
                    {"keyword": "topic three", "suggested_title": "Topic Three"},
                ]
            },
        }

    def _create_report(self):
        report_date = timezone.localdate()
        return ArticlePerformanceReport.objects.create(
            organization=self.org,
            report_date=report_date,
            window_start=report_date - timedelta(days=7),
            window_end=report_date - timedelta(days=1),
            prior_window_start=report_date - timedelta(days=14),
            prior_window_end=report_date - timedelta(days=8),
            payload={
                "window": {"days": 7},
                "headline": {
                    "humanVisits": 11,
                    "engagedReaderRate": 0.4545,
                    "ctaClickers": 2,
                    "ctaConversionRate": 0.1818,
                    "visitsDelta": 4,
                },
                "articles": [],
            },
        )

    def test_legacy_variable_shape_without_analytics_sid(self):
        variables = _whatsapp_topic_variables(self.run, self.callback_data)
        self.assertEqual(
            variables,
            {
                "1": "wadigest.example.com",
                "2": "Topic One",
                "3": "Topic Two",
                "4": "Topic Three",
            },
        )

    @override_settings(TWILIO_WHATSAPP_TOPIC_ANALYTICS_CONTENT_SID="HXanalytics")
    def test_analytics_variable_shape_with_digest(self):
        self._create_report()
        digest = _article_performance_digest(self.run)
        variables = _whatsapp_topic_variables(self.run, self.callback_data, digest=digest)
        self.assertEqual(variables["1"], "wadigest.example.com")
        self.assertEqual(
            variables["2"], "11 visits (+4 vs prior) · 45% engaged · 2 CTA clickers"
        )
        self.assertEqual(
            [variables["3"], variables["4"], variables["5"]],
            ["Topic One", "Topic Two", "Topic Three"],
        )

    @override_settings(TWILIO_WHATSAPP_TOPIC_ANALYTICS_CONTENT_SID="HXanalytics")
    def test_analytics_variable_shape_without_digest_uses_fallback(self):
        variables = _whatsapp_topic_variables(self.run, self.callback_data)
        self.assertEqual(variables["2"], "No measured visits yet.")
        self.assertEqual(variables["5"], "Topic Three")

    @override_settings(
        TWILIO_WHATSAPP_TOPIC_ANALYTICS_CONTENT_SID="HXanalytics",
        TWILIO_WHATSAPP_TOPIC_CONTENT_SID="HXlegacy",
        TWILIO_ACCOUNT_SID="AC-test",
        TWILIO_AUTH_TOKEN="token-test",
        TWILIO_WHATSAPP_FROM="+61400000001",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_send_uses_analytics_template_and_matching_variables(self, mock_post):
        mock_post.return_value = _Response(200, {"sid": "SM-wa-1"})
        self._create_report()

        deliveries = send_topic_selection(self.callback_data)

        self.assertEqual(
            [delivery.status for delivery in deliveries], [NotificationDeliveryStatus.SENT]
        )
        twilio_call = next(
            call for call in mock_post.call_args_list if "api.twilio.com" in call.args[0]
        )
        payload = twilio_call.kwargs["data"]
        self.assertEqual(payload["ContentSid"], "HXanalytics")
        variables = json.loads(payload["ContentVariables"])
        self.assertIn("45% engaged", variables["2"])
        self.assertEqual(variables["5"], "Topic Three")

    @override_settings(
        TWILIO_WHATSAPP_TOPIC_CONTENT_SID="HXlegacy",
        TWILIO_ACCOUNT_SID="AC-test",
        TWILIO_AUTH_TOKEN="token-test",
        TWILIO_WHATSAPP_FROM="+61400000001",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_send_keeps_legacy_template_when_analytics_sid_unset(self, mock_post):
        mock_post.return_value = _Response(200, {"sid": "SM-wa-2"})
        self._create_report()

        send_topic_selection(self.callback_data)

        twilio_call = next(
            call for call in mock_post.call_args_list if "api.twilio.com" in call.args[0]
        )
        payload = twilio_call.kwargs["data"]
        self.assertEqual(payload["ContentSid"], "HXlegacy")
        variables = json.loads(payload["ContentVariables"])
        self.assertEqual(variables["2"], "Topic One")
        self.assertNotIn("5", variables)


@override_settings(
    CONTENT_FACTORY_URL="https://content-factory.test",
    CONTENT_FACTORY_API_KEY="cf-key",
    DEFAULT_BACKEND_URL="https://api.test",
    COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test",
)
class AutomationPointsPauseTests(TestCase):
    """B18: one insufficient-points result pauses the automation and tells the founder once."""

    def setUp(self):
        self.org = Organization.objects.create(name="Points Co", domain="automation.example.com",
                                               competitors=["competitor.example.com"], seed_keywords=["k"])
        self.user = User.objects.create_user(email="writer@example.com")
        self.user.slack_id = "U_WRITER"
        self.user.save(update_fields=["slack_id"])
        self.automation = create_or_update_research_automation(
            domain=self.org.domain, channel_type=NotificationChannelType.EMAIL, route_id=self.user.email,
            user=self.user, timezone_name="Australia/Melbourne", frequency_per_day=1, local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE)
        OrganizationContentConfig.objects.update_or_create(organization=self.org, defaults={"daily_discovery_enabled": True})

    def _refusal(self):
        return InsufficientRooPointsError({"message": "Finding topics uses 6 points. You have 2.",
                                           "error_code": "INSUFFICIENT_ROO_POINTS", "required_points": 6,
                                           "current_balance": 2, "cost_points": 6})

    @patch("integrations.services.research_automations._content_factory_balance_for_user", return_value=2)
    @patch("integrations.services.notification_adapters._send_email", return_value=(True, "email-1", {}))
    @patch("integrations.services.research_automations.charge_content_factory_topic_generation_for_user")
    @patch("content_factory.vibe_marketing_views._queue_content_factory_run")
    def test_one_points_refusal_pauses_cancels_and_notifies_once(self, mock_queue, mock_charge, mock_post, _balance):
        from integrations.services.daily_research_policy import MEMORY_KEY, POINTS_PAUSE_REASON
        mock_charge.side_effect = self._refusal()
        night_one = datetime(2026, 3, 23, 21, 5, tzinfo=dt_timezone.utc)
        result = run_research_automation_scheduler(now=night_one)
        self.assertEqual(result["failed"], 1)
        mock_queue.assert_not_called()
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.PAUSED)
        memory = self.automation.metadata[MEMORY_KEY]
        self.assertEqual(memory["pause_reason"], POINTS_PAUSE_REASON)
        self.assertEqual((memory["points_required"], memory["points_balance"]), (6, 2))
        self.assertFalse(OrganizationContentConfig.objects.get(organization=self.org).daily_discovery_enabled)
        notices = NotificationDelivery.objects.filter(event_type="automation_paused_points")
        self.assertEqual(notices.count(), 1)
        self.assertEqual(notices.get().status, NotificationDeliveryStatus.SENT)
        sent = str(mock_post.call_args)
        self.assertIn("you need 4 more", sent)
        self.assertIn("https://chat.example.test/my-startup/credits", sent)

        # The following nights neither charge, dispatch nor notify again.
        for day in (1, 2):
            run_research_automation_scheduler(now=night_one + timedelta(days=day))
        self.assertEqual(mock_charge.call_count, 1)
        self.assertEqual(NotificationDelivery.objects.filter(event_type="automation_paused_points").count(), 1)
        self.assertFalse(AutomationRun.objects.filter(status=AutomationRunStatus.SCHEDULED).exists())

    @patch("integrations.services.research_automations._content_factory_balance_for_user", return_value=2)
    @patch("integrations.services.notification_adapters._send_email", return_value=(True, "email-1", {}))
    @patch("integrations.services.research_automations.charge_content_factory_topic_generation_for_user")
    @patch("content_factory.vibe_marketing_views._queue_content_factory_run")
    def test_a_topped_up_wallet_resumes_only_a_points_pause(self, mock_queue, mock_charge, mock_post, balance):
        from integrations.services.daily_research_policy import MEMORY_KEY, pause_for_insufficient_points
        self.assertTrue(pause_for_insufficient_points(self.org, required_points=6, current_balance=2))
        self.assertFalse(pause_for_insufficient_points(self.org, required_points=6, current_balance=2))
        night = datetime(2026, 3, 24, 21, 5, tzinfo=dt_timezone.utc)
        self.assertEqual(run_research_automation_scheduler(now=night)["resumed_after_points"], 0)
        balance.return_value = 6
        mock_queue.return_value = _queued_content_factory_run("discovery-after-top-up")
        mock_charge.return_value = (self.user, Ledger.objects.create(
            user=self.user, kind="SPEND", source="CONTENT_FACTORY", delta=-6), 6)
        result = run_research_automation_scheduler(now=night + timedelta(days=1))
        self.assertEqual(result["resumed_after_points"], 1)
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.ACTIVE)
        self.assertNotIn("pause_reason", self.automation.metadata[MEMORY_KEY])
        self.assertTrue(OrganizationContentConfig.objects.get(organization=self.org).daily_discovery_enabled)

        # A founder's own pause is never lifted by a balance.
        from integrations.services.daily_research_policy import record_manual_pause
        record_manual_pause(self.org)
        self.assertEqual(run_research_automation_scheduler(now=night + timedelta(days=2))["resumed_after_points"], 0)

    @patch("integrations.services.research_automations.get_content_factory_research_cost_points", return_value=6)
    @patch("integrations.services.research_automations._content_factory_balance_for_user", return_value=3)
    def test_a_refusal_without_numbers_waits_for_the_price_of_a_run(self, balance, _cost):
        from integrations.services.daily_research_policy import pause_for_insufficient_points
        from integrations.services.research_automations import resume_automations_paused_for_points
        self.assertTrue(pause_for_insufficient_points(self.org))
        self.assertEqual(resume_automations_paused_for_points(), 0)
        balance.return_value = 6
        self.assertEqual(resume_automations_paused_for_points(), 1)
        # The wallet checked is the one dispatch charges (the billing actor).
        self.assertEqual(balance.call_args.args[0], self.user)

    def test_a_content_factory_points_refusal_also_pauses(self):
        from integrations.services.notification_adapters import send_error
        run = AutomationRun.objects.create(
            automation=self.automation, scheduled_for_at=datetime(2026, 3, 23, 21, 0, tzinfo=dt_timezone.utc),
            local_date=datetime(2026, 3, 24).date(), slot_index=0, status=AutomationRunStatus.QUEUED,
            idempotency_key="research-automation:points:2026-03-24:0")
        with patch("integrations.services.notification_adapters.send_automation_paused_points") as notice:
            send_error({"event_type": "error", "job_id": "cf-1", "error_code": "INSUFFICIENT_ROO_POINTS",
                        "required_points": 6, "current_balance": 1,
                        "notification_context": notification_context_for_run(run)})
            send_error({"event_type": "error", "job_id": "cf-1", "error_code": "INSUFFICIENT_ROO_POINTS",
                        "notification_context": notification_context_for_run(run)})
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.PAUSED)
        notice.assert_called_once()


@override_settings(COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test")
class EmptyResearchNightTests(TestCase):
    """B23: scheduled research that finds nothing new is a completed, empty night."""

    def setUp(self):
        self.client = APIClient()
        self.client.credentials(HTTP_X_API_KEY="test-roo-key")
        self.override = override_settings(ROO_API_KEY="test-roo-key", INTERNAL_API_KEY="test-roo-key")
        self.override.enable()
        self.org = Organization.objects.create(name="Vyavos", domain="vyavos.example.com",
                                               competitors=["competitor.example.com"], seed_keywords=["clinic ops"])
        self.user = User.objects.create_user(email="founder@vyavos.example.com")
        self.automation = create_or_update_research_automation(
            domain=self.org.domain, channel_type=NotificationChannelType.EMAIL, route_id=self.user.email,
            user=self.user, timezone_name="Australia/Melbourne", frequency_per_day=1, local_send_times=["08:00"],
            consent_state=NotificationConsentState.ACTIVE)

    def tearDown(self):
        self.override.disable()

    def _night(self, day, *, slot_index=0):
        scheduled = datetime(2026, 3, 23, 21, 0, tzinfo=dt_timezone.utc) + timedelta(days=day)
        return AutomationRun.objects.create(
            automation=self.automation, scheduled_for_at=scheduled, local_date=(scheduled + timedelta(hours=11)).date(),
            slot_index=slot_index, status=AutomationRunStatus.QUEUED, content_factory_run_id=f"vyavos-night-{day}",
            idempotency_key=f"research-automation:vyavos:{day}:{slot_index}")

    def _empty(self, run, reason="no_opportunities"):
        response = self.client.post(reverse("content_factory_callback"), {
            "event_type": "research_empty", "job_id": run.content_factory_run_id, "run_id": run.content_factory_run_id,
            "domain": self.org.domain, "workflow": "auto_discovery", "outcome": "empty", "empty_reason": reason,
            "empty_detail_code": "NO_OPPORTUNITIES", "notification_context": notification_context_for_run(run),
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response

    @patch("integrations.services.notification_adapters._send_email", return_value=(True, "email-1", {}))
    def test_vyavos_three_empty_nights_no_failure_no_alert_one_notice(self, mock_post):
        runs = [self._night(day) for day in range(4)]
        for run in runs[:3]:
            self._empty(run)
            self._empty(run)  # A callback replay counts once.
        for run in runs[:3]:
            run.refresh_from_db()
            self.assertEqual(run.status, AutomationRunStatus.COMPLETED)
            self.assertEqual(run.last_error, "")
        self.assertFalse(AutomationRun.objects.filter(status=AutomationRunStatus.FAILED).exists())
        self.assertFalse(NotificationDelivery.objects.filter(event_type="error").exists())
        notices = NotificationDelivery.objects.filter(event_type="research_empty")
        self.assertEqual(notices.count(), 1)
        self.assertEqual(notices.get().automation_run_id, runs[2].id)
        self.assertIn("Add seed topics or competitors", str(mock_post.call_args))
        self.assertIn("https://chat.example.test/my-startup/settings", str(mock_post.call_args))
        # A fourth empty night in the same streak does not notify again.
        self._empty(runs[3])
        self.assertEqual(NotificationDelivery.objects.filter(event_type="research_empty").count(), 1)
        self.automation.refresh_from_db()
        self.assertEqual(self.automation.status, ResearchAutomationStatus.ACTIVE)

    @patch("integrations.services.notification_adapters._send_email", return_value=(True, "email-1", {}))
    def test_a_gap_or_a_night_with_topics_starts_a_new_streak(self, mock_post):
        from integrations.services.daily_research_policy import reset_empty_streak
        self._empty(self._night(0))
        self._empty(self._night(1))
        self._empty(self._night(3))  # Night 2 missing: the streak restarts.
        self._empty(self._night(4))
        self.assertFalse(NotificationDelivery.objects.filter(event_type="research_empty").exists())
        reset_empty_streak(self.org)  # Topics were delivered.
        self._empty(self._night(5))
        self._empty(self._night(6))
        self.assertFalse(NotificationDelivery.objects.filter(event_type="research_empty").exists())
        self._empty(self._night(7))
        self.assertEqual(NotificationDelivery.objects.filter(event_type="research_empty").count(), 1)

    def test_an_empty_night_refunds_its_own_job_once(self):
        run = self._night(0)
        ContentFactoryJob.objects.create(job_id=run.content_factory_run_id, domain=self.org.domain,
                                         slack_user_id="", status="queued", request_meta={})
        with patch("integrations.services.article_generation.maybe_auto_refund_terminal_failure",
                   return_value=(True, 6)) as refund:
            response = self._empty(run)
        refund.assert_called_once()
        self.assertEqual(refund.call_args.kwargs["error_code"], "NO_OPPORTUNITIES")
        self.assertEqual(response.json()["refunded_points"], 6)
        self.assertEqual(ContentFactoryJob.objects.get(job_id=run.content_factory_run_id).status, "completed")

    def test_a_late_empty_callback_after_topics_or_for_another_job_changes_nothing(self):
        delivered = self._night(0)
        delivered.selected_topic = "clinic rostering"
        delivered.status = AutomationRunStatus.GENERATING
        delivered.save(update_fields=["selected_topic", "status"])
        other = self._night(1)
        for run in (delivered, other):
            ContentFactoryJob.objects.create(job_id=run.content_factory_run_id, domain=self.org.domain,
                                             slack_user_id="", status="queued", request_meta={})
        with patch("integrations.services.article_generation.maybe_auto_refund_terminal_failure",
                   return_value=(True, 6)) as refund:
            self.assertEqual(self._empty(delivered).json()["status"], "ignored")
            response = self.client.post(reverse("content_factory_callback"), {
                "event_type": "research_empty", "job_id": "someone-elses-run", "run_id": "someone-elses-run",
                "domain": self.org.domain, "workflow": "auto_discovery", "outcome": "empty",
                "empty_reason": "no_opportunities", "notification_context": notification_context_for_run(other),
            }, format="json")
            self.assertEqual(response.json()["status"], "ignored")
        refund.assert_not_called()
        delivered.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(delivered.status, AutomationRunStatus.GENERATING)
        self.assertEqual(other.status, AutomationRunStatus.QUEUED)

    def test_a_manual_run_is_not_an_empty_night(self):
        run = self._night(0, slot_index=100)
        self.assertEqual(notification_context_for_run(run)["automation_trigger"], "manual")
        self._empty(run)
        run.refresh_from_db()
        self.assertEqual(run.status, AutomationRunStatus.QUEUED)
        self.assertNotIn("empty_nights", (self.automation.metadata or {}).get("daily_research", {}))

    def test_scheduled_slots_carry_the_scheduled_trigger(self):
        self.assertEqual(notification_context_for_run(self._night(0))["automation_trigger"], "scheduled")
