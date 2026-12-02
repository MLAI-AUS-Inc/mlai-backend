from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from content_factory import founder_journey_alerts as alerts, staff_alert_rules
from content_factory.service_views import ContentFactoryCallbackView


class FounderIncidentDeliveryTests(SimpleTestCase):
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)

    def setUp(self):
        self.context = {
            "org_id": 88, "domain": "founder.example", "company_id": None, "run_id": "run",
            "workflow": "article_system_setup", "run_status": "failed", "owner_cancel": False,
            "stop_code": "APPLICATION_ROOT_VERIFICATION_REQUIRED", "lead_code": "", "step_attempts": 0,
            "staff_link": "",
        }

    def receipt(self, reason, **fields):
        return {
            "alert_id": reason, "alert_reason": reason, "run_id": "run", "state": "pending",
            "incident_generation": 1, **fields,
        }

    def delivery(self, receipt, *peers):
        return alerts._incident_delivery(
            receipt, {alerts.RECEIPTS_KEY: {peer["alert_id"]: peer for peer in peers}},
            self.context, "C1", self.now,
        )

    def test_late_code_reclassifies_pending_receipt_and_preserves_zero(self):
        receipt = self.receipt("codeless_terminal", details={"attempts": 0, "self_heal_attempts": 0})
        text = alerts.alert_text(receipt, self.context)
        self.assertIn("(run_terminal)", text)
        self.assertIn("Most attempts on one workflow step: 0.", text)
        self.assertIn("Self-heal attempts: 0.", text)
        self.assertNotIn("codeless_terminal", text)

    def test_replay_shares_one_primary_message_and_threads_staff_handoff(self):
        pending = self.receipt("run_terminal", attempts=1)
        duplicate = self.receipt("codeless_terminal")
        self.assertEqual(self.delivery(duplicate, pending)[0], "defer")
        sent = {**pending, "state": "sent", "message_id": "1.9", "channel_id": "C1"}
        self.assertEqual(self.delivery(duplicate, sent), ("grouped", "run_terminal", ""))
        staff = self.receipt("our_team_item")
        self.assertEqual(self.delivery(staff, sent), ("send", "our_team_item", "1.9"))
        new_attempt = self.receipt("codeless_terminal", incident_generation=2)
        self.assertEqual(self.delivery(new_attempt, sent), ("send", "codeless_terminal", ""))

    def test_owner_cancel_and_recovered_run_suppress_pending_stop_notices(self):
        self.context["owner_cancel"] = True
        self.assertEqual(self.delivery(self.receipt("run_terminal"))[0], "superseded")
        self.context.update(owner_cancel=False, run_status="completed")
        self.assertEqual(self.delivery(self.receipt("codeless_terminal"))[0], "superseded")

    def test_alert_readers_agree_on_old_failure_code_and_update_workflow(self):
        run = SimpleNamespace(result={"failure_code": "APPLICATION_ROOT_VERIFICATION_REQUIRED"},
                              run_request={}, run_id="run", workflow="startup_monthly_update")
        details = staff_alert_rules.enrich_alert_details({}, organization=SimpleNamespace(billing_user_id=None), run=run)
        self.assertEqual(details["code"], alerts.alert_stop_code(run.result))
        self.assertEqual(details["item"], "monthly_update")
        self.assertNotIn("self_heal_attempts", details)


class SetupCallbackNoticeTests(SimpleTestCase):
    @override_settings(FOUNDER_TOOLS_URL="https://founder.example", MY_STARTUP_DELIVERY_LINKS_ENABLED=False)
    @patch("integrations.services.slack.SlackService.send_dm")
    @patch("organizations.models.Organization.objects.get")
    @patch("content_factory.models.ContentFactoryJob.objects")
    def test_scaffold_with_no_pr_links_to_founder_review(self, jobs, get_org, send_dm):
        jobs.filter.return_value.first.return_value = None
        config = get_org.return_value.content_config
        config.article_system = {}
        result = ContentFactoryCallbackView()._dispatch_callback_event({
            "job_id": "setup-run", "domain": "example.test", "slack_user_id": "U123",
            "setup_status": "preview_ready", "preview_url": "https://preview.example/articles",
        }, event_type="scaffold_complete", job_id="setup-run")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(config.article_system["pending_article_system_setup"]["status"], "preview_ready")
        text = send_dm.call_args.args[1]
        self.assertIn("ready for review", text)
        self.assertIn("https://founder.example/founder-tools/marketing/runs/setup-run", text)
        self.assertNotIn("the PR could not be created", text)

    @patch("content_factory.service_views._sync_article_system_setup_callback_to_run")
    def test_pr_creation_failure_reaches_setup_reconciler(self, sync):
        data = {"run_id": "setup-run", "provider_status": 422}
        event = "article_system_setup_pr_create_failed"
        result = ContentFactoryCallbackView()._dispatch_callback_event(data, event_type=event, job_id="setup-run")
        self.assertEqual(result.data["status"], "received")
        sync.assert_called_once_with(data=data, event_type=event)
