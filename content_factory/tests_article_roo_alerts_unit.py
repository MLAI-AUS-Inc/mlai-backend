"""No network. The real outbox, scheduler and journey read use disposable rows."""
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from . import article_roo_alerts as notices
from .hosted_quality_alerts import queue_hosted_quality_review_alert
from .models import OrganizationContentConfig
from .setup_delivery_contract import digest
from .tests_article_publish_approval_unit import _review_run
from .tests_founder_journey_unit import JourneyFixture, make_run
from .website_journey import current_operation
from .website_models import WebsiteConnection, WebsiteConnectionOperation
from .website_operations import operation_summary, prepare_receipt
from .website_prepare import _persist_prepare_claim


@override_settings(CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID="501",
                   CONTENT_FACTORY_ROO_ESCALATION_SINCE="2020-01-01T00:00:00Z",
                   ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED=False,
                   COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au",
                   COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="T0000000000",
                   COMMUNITY_CHAT_ROO_SLACK_USER_ID="U0000000001")
class RooEscalationTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(domain="example.invalid", name="Private founder")
        self.site = WebsiteConnection.objects.create(organization=self.org, github_repo="private/website")
        self.cfg = OrganizationContentConfig.objects.create(organization=self.org, website_connection=self.site)
        self.op = WebsiteConnectionOperation.objects.create(action="prepare", state="running", connection=self.site,
            generation=1, idempotency_key="prepare", attempts=1, payload={"attempt": 1})
        self.op._claimed_at = self.op.updated_at
        self.op.state = "needs_attention"
        self.op.receipt = {
            "status": "staff_fixing", "message": "Checking.", "child_run_id": "private-run",
            "staff_fixing": {"since": timezone.now().isoformat(), "run_id": "private-run",
                             "repair_stop": "findings_unchanged", "exit": None},
        }
        self.run = ContentFactoryRun.objects.create(organization=self.org, run_id="private-run",
            workflow="article_system_setup", status="blocked",
            run_request={"website_connection_id": str(self.site.pk), "connection_generation": 1},
            result={"repair_receipt": {"exhausted": True, "rounds": 3, "stop": "findings_unchanged",
                                       "finding_codes": ["private article text"]}})
        self.client_stub = Mock()
        self.client_stub.auth_test.return_value = {"ok": True, "user_id": "U0000000001", "team_id": "T0000000000"}
        self.client_stub.conversations_open.return_value = {
            "ok": True, "channel": {"user": "U0000000002", "id": "D0000000000", "is_im": True}}
        self.client_stub.chat_postMessage.return_value = {"channel": "D0000000000", "ts": "1700000001.0001", "ok": True}
        self.factory = self.enterContext(patch.object(notices, "_client", return_value=self.client_stub))
        self.roster = self.enterContext(patch("community_chat.volunteer.badges.recipients.coverage_for",
            return_value={501: SimpleNamespace(role="admin", slack_id="U0000000002")}))
        self.rows = WebsiteConnectionOperation.objects.filter(action="goal-alert")
        self.now = timezone.now() + timedelta(seconds=1)

    def save(self):
        _persist_prepare_claim(self.op, now=timezone.now())

    def test_winning_lease_sends_once_after_persistence_and_only_then_changes_explanation(self):
        self.save()
        self.save()
        notices.reserve_setup(self.op)
        self.assertEqual(self.rows.count(), 1)
        self.assertEqual(current_operation(self.site), self.op)
        self.assertEqual(prepare_receipt(self.op)["message"], "Checking.")
        self.factory.assert_not_called()
        self.assertEqual(notices.sweep(self.now), {"roo_sent": 1})
        self.assertEqual(notices.sweep(self.now), {})
        self.client_stub.conversations_open.assert_called_once_with(users=["U0000000002"], return_im=True)
        self.client_stub.chat_postMessage.assert_called_once()
        message = self.client_stub.chat_postMessage.call_args.kwargs
        self.assertEqual(message["channel"], "D0000000000")
        self.assertIn(str(self.org.pk), message["text"])
        for value in ("private", self.org.domain, "U0000000002", self.site.github_repo):
            self.assertNotIn(value, str(message) + str(self.rows.get().payload))
        self.assertEqual(prepare_receipt(self.op)["message"], notices.SENT)
        self.op.refresh_from_db()
        self.assertEqual(self.op.receipt["message"], "Checking.")
        self.assertEqual(self.op.state, "needs_attention")
        self.assertIsNone(self.op.next_attempt_at)

    def test_replaced_lease_cannot_reserve(self):
        self.op.attempts += 1
        self.save()
        self.assertFalse(self.rows.exists())

    def handoff(self, *, url="", status="failed"):
        from .website_content_files import settle_prepare

        ladder = {"outcome": "handoff_prepared", "tier": "content_files", "counts_as_published": False,
                  "content_files": {"pr_url": url} if url else {}}
        self.run.status = status
        self.run.result = {"setup_ladder": ladder}
        self.run.save()
        settle_prepare(self.op, self.run, ladder, now=timezone.now())

    def test_no_review_handoff_schedules_one_private_notice_only_on_claim_and_confirms_after_delivery(self):
        from .website_status import status_for_context
        self.op.payload.update(company_id="7")
        self.handoff()
        self.save()
        self.save()
        self.op.refresh_from_db()
        original = deepcopy(self.op.receipt)
        self.assertEqual(self.rows.count(), 1)
        queued = operation_summary(self.op)
        expected = {"state": "queued", "reference": self.rows.get().idempotency_key[-12:], "runId": self.run.run_id}
        self.assertEqual(queued["previewRecovery"], expected)
        self.assertIsNone(queued["nextAttemptAt"])
        self.assertFalse(queued["receipt"]["owner_can_retry"])
        self.assertNotIn("wiring", queued["receipt"]["message"].lower())
        self.factory.assert_not_called()
        self.assertEqual(notices.sweep(self.now), {"roo_sent": 1})
        self.assertEqual(notices.sweep(self.now), {})
        self.client_stub.chat_postMessage.assert_called_once()
        sent = operation_summary(self.op)
        self.assertEqual(sent["previewRecovery"], {**expected, "state": "acknowledged"})
        stale = deepcopy(self.op)
        stale.receipt["child_run_id"] = stale.receipt["content_files"]["run_id"] = "another-child"
        self.assertEqual(operation_summary(stale)["previewRecovery"]["state"], "paused")
        with self.settings(ARTICLES_WEBSITE_STATUS_V1_ENABLED=True):
            context = SimpleNamespace(company=SimpleNamespace(pk=7))
            status = status_for_context(context, self.cfg, journey={"operation": sent})
        self.assertEqual(status["previewRecovery"], sent["previewRecovery"])
        self.assertEqual(status["message"], sent["receipt"]["message"])
        self.assertEqual(status["state"], "stopped")
        self.assertIsNone(status["action"])
        self.op.refresh_from_db()
        self.assertEqual(self.op.receipt, original)

    def test_read_only_and_unknown_delivery_do_not_claim_a_review_or_issue_a_second_notice(self):
        self.handoff()
        self.op.save()
        for _ in range(2):
            self.assertEqual(operation_summary(self.op)["previewRecovery"]["state"], "paused")
        self.assertFalse(self.rows.exists())
        notices.reserve_setup(self.op)
        self.client_stub.chat_postMessage.side_effect = TimeoutError
        self.assertEqual(notices.sweep(self.now), {"roo_unknown": 1})
        notices.reserve_setup(self.op)
        self.assertEqual(notices.sweep(self.now), {})
        self.assertEqual(operation_summary(self.op)["previewRecovery"]["state"], "paused")
        self.client_stub.chat_postMessage.assert_called_once()

    def test_only_the_current_review_link_or_scoped_approval_is_an_action(self):
        url = "https://github.com/private/website/pull/41"
        self.handoff(url=url)
        self.save()
        self.op.refresh_from_db()
        self.assertEqual(operation_summary(self.op)["previewRecovery"],
                         {"state": "review_required", "reviewUrl": url, "runId": self.run.run_id})
        self.assertFalse(self.rows.exists())
        for bad in ("https://github.com/other/website/pull/41", url+"?token=private", url+"\n", url+"/files",
                    "https://github.com/private/website/pull/40"):
            self.op.receipt["content_files"]["pr_url"] = bad
            self.op.save()
            card = operation_summary(self.op)
            self.assertEqual(card["previewRecovery"], {"state": "paused"})
            self.assertNotIn("pr_url", card["receipt"]["content_files"])
            self.assertEqual(self.op.receipt["content_files"]["pr_url"], bad)
        self.handoff(url=url)
        self.op.save()
        self.run.result["setup_ladder"]["content_files"]["pr_number"] = 42
        self.run.save()
        self.assertEqual(operation_summary(self.op)["previewRecovery"], {"state": "paused"})
        self.run.result["setup_ladder"]["content_files"].pop("pr_number")
        self.run.run_request["request"] = {"website_connection_id": str(self.site.pk), "connection_generation": 2}
        self.run.save()
        self.assertEqual(operation_summary(self.op)["previewRecovery"], {"state": "paused"})
        self.run.run_request.pop("request")
        self.handoff(status="awaiting_approval")
        self.op.save()
        self.assertEqual(operation_summary(self.op)["previewRecovery"],
                         {"state": "review_required", "runId": self.run.run_id})
        self.run.status = "failed"
        self.run.save()
        self.assertEqual(operation_summary(self.op)["previewRecovery"], {"state": "paused"})
        self.assertFalse(self.rows.exists())

    def test_handoff_effects_are_fenced_by_current_source_child_operation_and_absence_of_a_pending_action(self):
        self.handoff()
        self.save()
        self.op.refresh_from_db()
        self.assertEqual(self.rows.count(), 1)
        for key in ("user_action", "remote_outcome_unknown", "retryable", "review_setup_run_id", "delivery_pending"):
            self.op.receipt[key] = True
            self.op.save()
            self.assertEqual(operation_summary(self.op)["previewRecovery"]["state"], "paused")
            del self.op.receipt[key]
        self.op.save()
        self.site.scan_snapshots.create(generation=1, detector_version="github_head", source_sha="e"*40)
        self.assertEqual(operation_summary(self.op)["previewRecovery"]["state"], "paused")
        self.assertEqual(notices.sweep(self.now), {"roo_fenced": 1})
        self.factory.assert_not_called()

    def test_superseding_preview_blocks_handoff_delivery_and_review_actions(self):
        self.handoff()
        self.save()
        self.op.refresh_from_db()
        ContentFactoryRun.objects.create(organization=self.org, run_id="newer", workflow="article_system_setup",
            run_request=self.run.run_request, status="awaiting_approval")
        self.assertEqual(notices.sweep(self.now), {"roo_fenced": 1})
        self.handoff(url="https://github.com/private/website/pull/41")
        self.op.save()
        self.assertEqual(operation_summary(self.op)["previewRecovery"], {"state": "paused"})
        self.factory.assert_not_called()

    def test_disabled_unknown_audience_and_stale_generation_do_not_reserve(self):
        for options in ({"CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID": ""},
                        {"CONTENT_FACTORY_ROO_ESCALATION_SINCE": "2026-02-02"},
                        {"CONTENT_FACTORY_ROO_ESCALATION_SINCE": "2099-02-02T00:00:00Z"},
                        {"FOUNDER_TEST_ORGANIZATION_IDS": str(self.org.pk)}):
            with self.settings(**options):
                notices.reserve_setup(self.op)
        self.op.generation = 2
        notices.reserve_setup(self.op)
        self.assertFalse(self.rows.exists())
        self.factory.assert_not_called()

    def test_do_not_page_for_active_repair_uncertainty_cancellation_or_missing_proof(self):
        for key in ("child_resume_pending", "remote_outcome_unknown", "reconciliation_required", "user_action"):
            self.op.receipt[key] = True
            notices.reserve_setup(self.op)
            self.op.receipt.pop(key)
        for status in ("running", "cancelled", "completed", "approval_required"):
            self.run.status = status
            self.run.save()
            notices.reserve_setup(self.op)
        self.run.status = "failed"
        self.run.result["self_heal_v1"] = {"pending_action": {"state": "reserved"}}
        self.run.save()
        notices.reserve_setup(self.op)
        self.run.result = {}
        self.run.save()
        notices.reserve_setup(self.op)
        self.assertFalse(self.rows.exists())

    def test_current_private_team_stop_binds_worker_receipt_and_hold(self):
        workflow = WebsiteConnectionOperation.objects.create(
            action="workflow", state="blocked", connection=self.site, generation=1,
            idempotency_key="setup", payload={"attempt": 1, "run_id": self.run.run_id})
        self.run.run_request.update(operation_id=str(workflow.pk), operation_attempt=1)
        scope = dict(self.run.run_request)
        outcome = {"stage": "verification", "reason": "verification_failed", "owner": "team",
                   "next_action": "none", "progress": 40, "checkpoint": "original"}
        stamp = digest([scope, self.run.run_id, 1, outcome])
        self.run.result = {"generation": 1, "state_version": 5, "delivery_v1": {"enrolled": True,
            "latest": {"scope": scope, "execution": [1, 5]},
            "adapter_progress_v1": {"outcome": outcome, "generation": 1, "binding": stamp, "scope": digest(scope)}}}
        self.op.receipt["staff_fixing"]["repair_stop"] = outcome["reason"]
        self.op.receipt["adapter_hold"] = {"reason": outcome["reason"], "attempt": 1,
                                           "key": digest([self.run.run_id, stamp, outcome["reason"]])}
        self.run.run_request.update(private_setup_review_v2=True, adapter_pool="astra-private-v2")
        self.run.save()
        notices.reserve_setup(self.op)
        self.assertFalse(self.rows.exists())
        self.run.run_request = scope
        self.run.save()
        workflow.payload.update(private_setup_review_v2=True, adapter_pool="astra-private-v2")
        workflow.save()
        self.save()
        self.assertEqual(self.rows.count(), 1)
        self.run.result["state_version"] = 6
        self.run.save()
        self.assertEqual(notices.sweep(self.now), {"roo_fenced": 1})
        self.factory.assert_not_called()

    def capture_rejection(self):
        from .website_connections import contract_for
        from . import website_setup_preview_views as views
        from .tests_website_setup_preview_unit import HEAD, SOURCE

        self.site.repository_id, self.site.branch = 123, "main"
        self.site.save()
        self.cfg.github_repo = self.site.github_repo
        self.cfg.save()
        workflow = WebsiteConnectionOperation.objects.create(connection=self.site, generation=self.site.generation,
            action="workflow", state="running", idempotency_key="capture-setup", payload={
                "workflow": self.run.workflow, "run_id": self.run.run_id, "attempt": 1, "expected_source_sha": SOURCE})
        self.run.domain, self.run.github_repo = self.org.domain, self.site.github_repo
        self.run.status, self.run.approval_state = "awaiting_approval", "approval_required"
        self.run.run_request = {**contract_for(self.site), "operation_id": str(workflow.pk), "operation_attempt": 1,
                                "expected_source_sha": SOURCE, "deletion_epoch": 0}
        self.run.result = {"status": "design_preview_ready", "source_sha": SOURCE,
                           "setup_ladder": {"head_sha": HEAD, "tier": "agentic"}}
        self.run.created_at = timezone.now() - timedelta(minutes=10)
        self.run.save()
        self.op.state = "running"
        self.op.receipt = {"child_run_id": self.run.run_id, "setup_run_id": self.run.run_id}
        ended = timezone.now() - timedelta(minutes=6)
        # Build the worker's payload independently of the backend's scope resolver.
        binding = {"run_id": self.run.run_id, "operation_id": str(workflow.pk), "operation_attempt": 1,
                   "execution_id": "", "website_connection_id": str(self.site.pk), "connection_generation": 1,
                   "repository_id": 123, "source_sha": SOURCE, "candidate_sha": HEAD}
        payload = {"capture_refusal": {"response_class": "proof_rejected", "binding_sha256": digest(binding)}}
        with patch.object(timezone, "now", return_value=ended):
            rejection = views._capture_rejection(self.run, payload)
        response = SimpleNamespace(status_code=409, capture_rejection=rejection)
        with patch.object(views.WebsiteSetupPreviewRecoveryView, "recover", return_value=response) as recover, \
                patch("content_factory.website_staff_fixing._alert"):
            self.assertTrue(views.await_exact_setup(self.op, self.run, None, user=None, now=ended))
            self.assertEqual(self.op.state, "pending")
            self.assertTrue(views.await_exact_setup(self.op, self.run, None, user=None, now=timezone.now()))
            recover.assert_called_once()
        self.assertEqual(self.op.receipt["staff_fixing"]["repair_stop"], "setup_capture_rejected")
        return self.op.payload[views.CAPTURE_CLAIM]

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True)
    def test_rejected_capture_is_private_deduplicated_and_bound_to_current_candidate(self):
        claim = self.capture_rejection()
        self.save()
        notices.reserve_setup(self.op)
        self.assertEqual(self.rows.count(), 1)
        self.assertFalse(notices.acknowledged(op=self.op))
        self.assertEqual(notices.sweep(self.now), {"roo_sent": 1})
        self.assertTrue(notices.acknowledged(op=self.op))
        self.client_stub.chat_postMessage.assert_called_once()
        self.assertNotIn(claim["result"]["candidate_sha"], str(self.rows.get().payload))
        self.run.result["setup_ladder"]["head_sha"] = "4" * 40
        self.run.save()
        self.assertFalse(notices.acknowledged(op=self.op))

    @override_settings(ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED=True)
    def test_unattempted_unsettled_ambiguous_or_stale_capture_cannot_page(self):
        from .tests_website_setup_preview_unit import preview
        claim = self.capture_rejection()
        for row, key, value in (
                (self.op.receipt["staff_fixing"], "repair_rounds", 0),
                (claim, "attempted", False), (claim, "until", (self.now + timedelta(minutes=5)).isoformat()), (claim, "result", {}),
                (claim["result"], "response_class", "timeout"), (claim["result"], "execution_id", "stale"),
                (claim["result"], "operation_attempt", 2), (claim["result"], "operation_id", "old"),
                (claim["result"], "connection_generation", True), (claim["result"], "run_id", "replaced"),
                (claim["result"], "candidate_sha", "5" * 40), (claim["result"], "source_sha", "5" * 40)):
            with self.subTest(key=key):
                original, row[key] = row[key], value
                notices.reserve_setup(self.op)
                self.assertFalse(self.rows.exists())
                row[key] = original
        self.save()
        self.run.result["setup_preview_v1"] = preview(run_id=self.run.run_id, website_connection_id=str(self.site.pk),
            connection_generation=1, repository_id=123, github_repo=self.site.github_repo)
        self.run.save()
        self.assertEqual(notices.sweep(self.now), {"roo_fenced": 1})
        self.factory.assert_not_called()

    def test_ambiguous_or_wrong_channel_never_acknowledges_or_retries(self):
        self.save()
        self.client_stub.chat_postMessage.return_value["channel"] = "D9999999999"
        self.assertEqual(notices.sweep(self.now), {"roo_unknown": 1})
        self.assertEqual(notices.sweep(self.now + timedelta(days=1)), {})
        self.client_stub.chat_postMessage.assert_called_once()
        self.assertFalse(notices.acknowledged(op=self.op))

    def test_retry_only_before_send_and_stop_after_three_claims(self):
        self.save()
        self.client_stub.auth_test.return_value["user_id"] = "U9999999999"
        self.assertEqual(notices.sweep(self.now), {"roo_queued": 1})
        self.assertEqual(notices.sweep(self.now + timedelta(minutes=6)), {"roo_queued": 1})
        self.assertEqual(notices.sweep(self.now + timedelta(minutes=12)), {"roo_exhausted": 1})
        self.assertEqual(notices.sweep(self.now + timedelta(days=1)), {})
        self.client_stub.chat_postMessage.assert_not_called()
        self.client_stub.conversations_open.assert_not_called()

    def test_admin_revoked_after_dm_open(self):
        self.save()
        self.roster.side_effect = [self.roster.return_value, {}]
        self.assertEqual(notices.sweep(self.now), {"roo_fenced": 1})
        self.client_stub.chat_postMessage.assert_not_called()

    def test_repair_wins_during_dm_open(self):
        self.save()

        def repair(**kwargs):
            WebsiteConnectionOperation.objects.filter(pk=self.op.pk).update(state="completed")
            return self.client_stub.conversations_open.return_value

        self.client_stub.conversations_open.side_effect = repair
        self.assertEqual(notices.sweep(self.now), {"roo_fenced": 1})
        self.client_stub.chat_postMessage.assert_not_called()

    def test_sender_crash_preserves_uncertainty(self):
        self.save()
        self.rows.update(state="roo_sending")
        self.assertEqual(notices.sweep(self.now + timedelta(days=1)), {})
        self.factory.assert_not_called()
        self.assertFalse(notices.acknowledged(op=self.op))

    def test_draft_exhausted_staff_hold_only_and_exact_preview_identity(self):
        self.run.workflow = "article_generation"
        self.run.status = "awaiting_approval"
        self.run.approval_state = "approval_required"
        self.run.result = deepcopy(_review_run().result)
        quality = self.run.result["article_preview_quality"]
        quality.update(status="blocking_findings", self_heal_exhausted=True, hold_owner="founder")
        self.run.save()
        queue_hosted_quality_review_alert(self.run)
        quality.update(hold_owner="staff", escalation="safety_review")
        self.run.save()
        queue_hosted_quality_review_alert(self.run)
        self.assertFalse(self.rows.exists())
        quality.update(escalation="quality_review")
        self.run.save()
        queue_hosted_quality_review_alert(self.run)
        queue_hosted_quality_review_alert(self.run)
        self.assertEqual(self.rows.count(), 1)
        self.assertEqual(notices.sweep(self.now), {"roo_sent": 1})
        self.assertTrue(notices.acknowledged(site=self.site, run=self.run))
        quality.update(inputs_sha256="c" * 64)
        self.run.save()
        self.assertFalse(notices.acknowledged(site=self.site, run=self.run))

    def test_no_repair_attempt_or_stale_authority_is_insufficient(self):
        self.run.result["repair_receipt"]["rounds"] = 0
        self.run.save()
        notices.reserve_setup(self.op)
        self.run.result["repair_receipt"]["rounds"] = 3
        self.run.run_request["connection_generation"] = 2
        self.run.save()
        notices.reserve_setup(self.op)
        self.assertFalse(self.rows.exists())

    def test_dm_address_must_be_the_intended_admin(self):
        self.save()
        self.client_stub.conversations_open.return_value["channel"]["user"] = "U9999999999"
        self.assertEqual(notices.sweep(self.now), {"roo_queued": 1})
        self.client_stub.chat_postMessage.assert_not_called()

    def test_changed_recipient_setting_cannot_replay_an_uncertain_send(self):
        self.save()
        self.client_stub.chat_postMessage.side_effect = TimeoutError("private")
        self.assertEqual(notices.sweep(self.now), {"roo_unknown": 1})
        with self.settings(CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID="502"):
            notices.reserve_setup(self.op)
            self.assertEqual(notices.sweep(self.now + timedelta(days=1)), {})
        self.assertEqual(self.rows.count(), 1)
        self.client_stub.chat_postMessage.assert_called_once()

    def test_lost_claim_or_disconnect_cannot_start_post(self):
        self.save()
        def replace(**kwargs):
            self.rows.update(attempts=2)
            return self.client_stub.conversations_open.return_value

        self.client_stub.conversations_open.side_effect = replace
        self.assertEqual(notices.sweep(self.now), {"lost_claim": 1})
        self.site.state = "disconnected"
        self.site.save()
        self.assertEqual(notices.sweep(self.now + timedelta(minutes=6)), {"roo_fenced": 1})
        self.client_stub.chat_postMessage.assert_not_called()


class FounderEscalationProjectionTests(JourneyFixture, TestCase):
    @override_settings(ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED=True)
    def test_accepted_notice_updates_existing_copy_only_across_contract_versions(self):
        run = make_run(self.org, status="approval_required", step="deliver", request={"delivery_mode": "review_draft"},
            result={"delivery_mode": "review_draft", "article_preview_quality": {
                "status": "blocking_findings", "self_heal_exhausted": True, "hold_owner": "staff"}})
        baseline = self.journey()
        self.assertNotEqual(baseline["body"], notices.SENT)
        with patch.object(notices, "acknowledged", return_value=True):
            sent = self.journey()
        self.assertStep(sent, "review", "working", next_kind="view_progress")
        self.assertEqual(sent["runId"], run.run_id)
        self.assertEqual(sent["body"], notices.SENT)
        self.assertEqual(next(s for s in sent["steps"] if s["id"] == sent["stage"])["copy"]["body"], notices.SENT)
        for key in ("stage", "state", "action", "next", "capabilities", "article", "deliveryMode", "holdingReason"):
            self.assertEqual(sent[key], baseline[key])


@override_settings(ARTICLES_ROO_ESCALATION_SHADOW_ENABLED=True,
                   ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE="2020-01-01",
                   CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID="",
                   CONTENT_FACTORY_ROO_ESCALATION_SINCE="")
class ShadowTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(domain="example.invalid", name="Example")
        self.site = WebsiteConnection.objects.create(organization=self.org, github_repo="example/site")
        OrganizationContentConfig.objects.create(organization=self.org, website_connection=self.site)
        self.run = ContentFactoryRun.objects.create(organization=self.org, run_id="setup-1",
            workflow="article_system_setup", status="failed",
            run_request={"website_connection_id": str(self.site.pk), "connection_generation": 1},
            result={"repair_receipt": {"exhausted": True, "rounds": 2, "stop": "repair_cap_reached"}})
        self.op = WebsiteConnectionOperation.objects.create(action="prepare", state="needs_attention", connection=self.site,
            generation=1, idempotency_key="prepare", attempts=1, payload={"attempt": 1}, receipt={
                "status": "staff_fixing", "child_run_id": self.run.run_id,
                "staff_fixing": {"since": timezone.now().isoformat(), "run_id": self.run.run_id,
                                 "repair_stop": "repair_cap_reached", "exit": None}})
        self.factory = self.enterContext(patch.object(notices, "_client"))
        self.roster = self.enterContext(patch.object(notices, "_recipient"))
        self.rows = WebsiteConnectionOperation.objects.filter(action="goal-alert")

    def test_shadow_counts_current_holds_without_a_recipient_and_without_effects(self):
        self.assertEqual(notices.sweep(), {"shadow": True, "sampled": 1, "setup": 1, "preview": 0})
        self.op.state = "pending"
        self.op.save()
        self.assertEqual(notices.sweep()["setup"], 0)
        self.assertFalse(self.rows.exists())
        self.factory.assert_not_called()
        self.roster.assert_not_called()

    @override_settings(CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID="501",
                       CONTENT_FACTORY_ROO_ESCALATION_SINCE="2020-01-01T00:00:00Z")
    def test_shadow_overrides_live_reservation_and_drain(self):
        notices.reserve_setup(self.op)
        self.assertFalse(self.rows.exists())
        with self.settings(ARTICLES_ROO_ESCALATION_SHADOW_ENABLED=False):
            notices.reserve_setup(self.op)
        self.assertEqual(notices.sweep()["setup"], 1)
        self.assertEqual(self.rows.get().attempts, 0)
        self.factory.assert_not_called()
        self.roster.assert_not_called()

    @override_settings(CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID="501",
                       CONTENT_FACTORY_ROO_ESCALATION_SINCE="2020-01-01T00:00:00Z")
    def test_history_horizon_and_later_activation_both_apply(self):
        for cutoffs in ({"ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE": "2099-01-01"},
                        {"CONTENT_FACTORY_ROO_ESCALATION_SINCE": "2099-01-01T00:00:00Z"}):
            with self.settings(**cutoffs):
                self.assertEqual(notices.sweep()["sampled"], 0)
                with self.settings(ARTICLES_ROO_ESCALATION_SHADOW_ENABLED=False):
                    notices.reserve_setup(self.op)
                    self.assertFalse(self.rows.exists())
