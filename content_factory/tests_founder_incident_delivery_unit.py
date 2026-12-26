from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from content_factory import founder_journey_alerts as alerts, founder_stuck_alerts, staff_alert_rules
from content_factory.service_views import ContentFactoryCallbackView, _sync_article_system_setup_callback_to_run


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

    def test_previous_generation_and_recovered_staff_rule_are_superseded(self):
        staff = self.receipt("our_team_item")
        self.context["incident_generation"] = 2
        self.assertEqual(self.delivery(staff)[0], "superseded")
        self.context.update(incident_generation=1, current_staff_rule=False)
        self.assertEqual(self.delivery(staff)[0], "superseded")

        run = SimpleNamespace(run_id="run", organization_id=88, workflow="article_system_setup", result={})
        for reason in ("run_terminal", "codeless_terminal", "our_team_item"):
            run.result = {"resume_generation": 1}
            previous_id = alerts.run_alert_id(run, reason)
            run.result = {"resume_generation": 2}
            self.assertNotEqual(previous_id, alerts.run_alert_id(run, reason))

    def test_alert_readers_agree_on_old_failure_code_and_update_workflow(self):
        run = SimpleNamespace(result={"failure_code": "APPLICATION_ROOT_VERIFICATION_REQUIRED"},
                              run_request={}, run_id="run", workflow="startup_monthly_update")
        details = staff_alert_rules.enrich_alert_details({}, organization=SimpleNamespace(billing_user_id=None), run=run)
        self.assertEqual(details["code"], alerts.alert_stop_code(run.result))
        self.assertEqual(details["item"], "monthly_update")
        self.assertNotIn("self_heal_attempts", details)

    def test_staff_read_which_service_refused_and_with_which_number(self):
        run = SimpleNamespace(result={"error_code": "DATAFORSEO_UNAVAILABLE",
                                      "diagnostics": {"provider": "dataforseo", "status_code": 40210, "words": "Insufficient Funds."}},
                              run_request={}, run_id="run", workflow="auto_discovery")
        details = staff_alert_rules.enrich_alert_details({}, organization=SimpleNamespace(billing_user_id=None), run=run)
        text = alerts.alert_text({"alert_reason": "run_terminal", "attempts": 1, "details": details}, {
            "org_id": 88, "domain": "", "company_id": "", "run_id": "run", "workflow": run.workflow, "run_status": "failed",
            "stop_code": "DATAFORSEO_UNAVAILABLE", "step_attempts": None, "staff_link": ""})
        self.assertIn("provider=dataforseo, provider_code=40210", text)
        self.assertNotIn("Insufficient", text)
        run.result = {"error_code": "INTERNAL_ERROR"}
        details = staff_alert_rules.enrich_alert_details({}, organization=SimpleNamespace(billing_user_id=None), run=run)
        self.assertFalse({"provider", "provider_code"} & set(details))

    def test_staff_read_which_of_our_accounts_is_used_up(self):
        used_up = "Error code: 429 - {'error': {'message': 'You exceeded your current quota', 'code': 'insufficient_quota'}}"
        for code, error, status_code, account in (
            ("OPENAI_UNAVAILABLE", used_up, None, "OpenAI"),
            ("OPENAI_UNAVAILABLE", "Error code: 429 - Rate limit reached", None, ""),
            ("DATAFORSEO_UNAVAILABLE", "", 40210, "DataForSEO"),
            ("DATAFORSEO_UNAVAILABLE", "", 50000, ""),
            ("INTERNAL_ERROR", used_up, None, ""),
        ):
            with self.subTest(code=code, account=account):
                run = MagicMock(pk=5, run_id="run", workflow="direct_generate", status="failed", error=error,
                                result={"error_code": code, "diagnostics": {"status_code": status_code}})
                receipt = {"run_pk": 5, "alert_reason": "run_terminal", "attempts": 1}
                with patch.object(alerts.ContentFactoryRun.objects, "filter") as runs, patch.object(alerts, "_admin_link", return_value=""):
                    runs.return_value.first.return_value = run
                    text = alerts.alert_text(receipt, alerts._alert_context(SimpleNamespace(), receipt))
                said = f"Code {code}. Our {account} account is used up. Top it up, and waiting articles go on by themselves."
                self.assertIs(said in text, bool(account), text)
                self.assertIs("used up" in text, bool(account), text)
                self.assertNotIn("quota", text)

    @patch.object(founder_stuck_alerts, "_names", return_value=("Startup", "Founder"))
    def test_prepare_notice_distinguishes_worker_claims_from_actual_dispatches(self, _names):
        condition = founder_stuck_alerts._operation_condition({
            "id": "op", "connection__organization_id": 88, "action": "prepare", "state": "needs_attention",
            "attempts": 25, "receipt__scan_dispatches": 1, "receipt__setup_dispatch_run_ids": ["one"],
            "receipt__deployment_attempts": 0,
        }, kind="stopped", stuck_since=self.now)
        details = {**condition.details, "step": condition.step, "kind": condition.kind}
        text = founder_stuck_alerts.stuck_alert_text({"details": details, "attempts": 1}, self.context)
        for expected in ("Worker claims 25.", "Scan dispatches 1.", "Setup dispatches 1.",
                         "Deployment attempts 0.", "Alert delivery attempt 1 of 3."):
            self.assertIn(expected, text)

    @override_settings(CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID="C000000001")
    def test_sweep_racing_delivery_defers_duplicate_and_threads_staff_handoff(self):
        receipts = {
            reason: self.receipt(reason, attempts=0)
            for reason in ("codeless_terminal", "run_terminal", "our_team_item")
        }
        row = SimpleNamespace(organization_id=88)

        class Target:
            def __init__(self, reason):
                self.reason = reason

            def lock(self):
                return row, {alerts.RECEIPTS_KEY: receipts}, dict(receipts[self.reason])

            def write(self, _row, _container, receipt):
                receipts[self.reason] = dict(receipt)

        def pending(_orgs, reasons):
            return [(Target(key), receipt) for key, receipt in receipts.items()
                    if receipt["state"] == "pending" and (reasons is None or key in reasons)]

        messages = []

        def send(channel, text, identifier, **kwargs):
            messages.append((channel, text, identifier, kwargs))
            if len(messages) == 1:
                racing = alerts._deliver(now=self.now, limit=2, reasons={"run_terminal", "our_team_item"})
                self.assertEqual(racing["sent"], 0)
            return True, f"1.{len(messages)}"

        with (patch.object(alerts, "_pending_targets", side_effect=pending),
              patch.object(alerts, "_alert_context", return_value=self.context),
              patch.object(alerts.transaction, "atomic", side_effect=nullcontext),
              patch.object(alerts, "_mirror_settled"),
              patch.object(alerts, "_post", side_effect=send)):
            outcome = alerts._deliver(now=self.now, limit=3)
            self.assertEqual(outcome["sent"], 2)
            self.assertEqual(alerts._deliver(now=self.now, limit=3)["sent"], 0)

        self.assertEqual(receipts["run_terminal"]["state"], "grouped")
        self.assertIn("(run_terminal)", messages[0][1])
        self.assertEqual(messages[0][3], {})
        self.assertEqual(messages[1][3], {"thread_ts": "1.1"})
        self.assertIn("Staff action", messages[1][1])


class SetupCallbackNoticeTests(SimpleTestCase):
    @override_settings(FOUNDER_TOOLS_URL="https://founder.example", MY_STARTUP_DELIVERY_LINKS_ENABLED=False)
    @patch("integrations.services.slack.SlackService.send_dm")
    @patch("organizations.models.Organization.objects.get")
    @patch("content_factory.models.ContentFactoryJob.objects")
    @patch("content_factory.service_views.OrganizationContentConfig.objects")
    def test_scaffold_with_no_pr_links_to_founder_review(self, configs, jobs, get_org, send_dm):
        jobs.filter.return_value.first.return_value = None
        config = configs.select_for_update.return_value.get.return_value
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

    @patch("integrations.services.slack.SlackService.send_dm")
    @patch("organizations.models.Organization.objects.get")
    @patch("content_factory.models.ContentFactoryJob.objects")
    @patch("content_factory.service_views.OrganizationContentConfig.objects")
    @patch("content_factory.service_views.ContentFactoryRun.objects")
    def test_old_scaffold_callback_cannot_clear_a_newer_selected_review(self, runs, configs, jobs, _get_org, send_dm):
        runs.filter.return_value.values_list.return_value = []
        jobs.filter.return_value.first.return_value = None
        config = configs.select_for_update.return_value.get.return_value
        selected = {"setup_run_id": "new", "status": "preview_ready", "updated_at": "2026-12-02T02:01:00Z"}
        config.article_system = {"pending_article_system_setup": selected}
        result = ContentFactoryCallbackView()._dispatch_callback_event({
            "job_id": "old", "domain": "example.test", "slack_user_id": "U123", "already_exists": True,
            "emitted_at": "2026-12-02T02:00:00Z",
        }, event_type="scaffold_complete", job_id="old")
        self.assertEqual(result.data["status"], "ignored_stale_setup")
        self.assertEqual(config.article_system["pending_article_system_setup"], selected)
        send_dm.assert_not_called()

    @patch("content_factory.service_views._sync_article_system_setup_callback_to_run")
    def test_pr_creation_failure_reaches_setup_reconciler(self, sync):
        data = {"run_id": "setup-run", "provider_status": 422}
        event = "article_system_setup_pr_create_failed"
        result = ContentFactoryCallbackView()._dispatch_callback_event(data, event_type=event, job_id="setup-run")
        self.assertEqual(result.data["status"], "received")
        sync.assert_called_once_with(data=data, event_type=event)

    @patch("content_factory.service_views.bind_dispatch_token_run")
    @patch("content_factory.service_views._update_pending_article_system_setup_for_domain")
    @patch("content_factory.service_views.ContentFactoryRun.objects")
    def test_pr_failure_preserves_the_approved_preview_and_ignores_late_failure_after_success(
        self, runs, update_pending, _bind
    ):
        run = SimpleNamespace(
            workflow="article_system_setup", domain="example.test", github_repo="team/site",
            result={"preview_url": "https://preview.example/articles",
                    "article_system_setup": {"branch_name": "review/approved"}},
            status="approval_required", approval_state="approval_required",
            last_event_emitted_at=None, current_step="await_review",
            slack_user_id="", artifact_root="", step_order=[], acceptance_summary={},
            verification_summary={}, run_request={}, resume_available=True,
        )
        runs.filter.return_value.first.return_value = run
        runs.update_or_create.return_value = (run, False)
        data = {"run_id": "setup-run", "provider_status": 422, "error": "untrusted provider output"}
        event = "article_system_setup_pr_create_failed"
        _sync_article_system_setup_callback_to_run(data=data, event_type=event)
        saved = runs.update_or_create.call_args.kwargs["defaults"]
        self.assertEqual(saved["status"], "blocked")
        self.assertEqual(saved["approval_state"], "approved")
        self.assertEqual(saved["current_step"], "create_pull_request")
        self.assertFalse(saved["resume_available"])
        self.assertEqual(saved["result"]["preview_url"], "https://preview.example/articles")
        self.assertEqual(saved["result"]["pr_creation_failure"]["provider_status"], 422)
        self.assertEqual(saved["result"]["pr_creation_failure"]["branch_name"], "review/approved")
        self.assertNotIn("untrusted provider output", str(saved))
        self.assertEqual(update_pending.call_args.kwargs["status"], "setup_pr_create_failed")

        run.status, run.approval_state = "denied", "denied"
        _sync_article_system_setup_callback_to_run(data=data, event_type=event)
        self.assertEqual(runs.update_or_create.call_count, 1)
        run.status = "completed"
        run.result["pr_url"] = "https://github.com/team/site/pull/23"
        _sync_article_system_setup_callback_to_run(data=data, event_type=event)
        self.assertEqual(runs.update_or_create.call_count, 1)
