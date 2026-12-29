"""The daily research is paid once and started under one key. Also who the writer may write for."""
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from content_factory import service_views as service, vibe_marketing_views as marketing
from content_factory.models import AutomationRunStatus
from integrations.services import article_generation as billing, research_automations as research


class ResearchAutomationBillingTests(SimpleTestCase):
    def setUp(self):
        # These legacy fixtures have no admitted canonical Run. Model the new
        # read selectors while exercising the actual ownership/refund guards.
        from workflow_runs.models import ContentFactoryRun
        rows = MagicMock(name="unadmitted_research_runs")
        rows.filter.return_value = rows.order_by.return_value = rows.select_for_update.return_value = rows
        rows.__getitem__.return_value = rows
        rows.first.return_value = None
        rows.iterator.return_value = iter(())
        rows.__iter__.return_value = iter(())
        canonical = patch.object(ContentFactoryRun, "objects", rows)
        canonical.start()
        self.addCleanup(canonical.stop)
        self.user = Obj(pk=7, id=7)
        self.org = Obj(pk=9, domain="fixture.test")
        self.automation = Obj(status="active", pause_if_unanswered=False, organization=self.org, organization_id=9, user=self.user, notification_channel=Obj(user=self.user))
        self.run = Obj(pk="run-1", slot_index=0, id="run-1", automation_id="automation-1", automation=self.automation,
            status=AutomationRunStatus.SCHEDULED, last_error="", save=Mock(),
            idempotency_key="research-automation:automation-1:2026-10-04:0", scheduled_for_at=timezone.now())
        self.payload = {"domain": "fixture.test", "requested_topic_count": 3, "requested_by_slack_user_id": "mlai_user:7"}

    def harness(self, stack, *, remote=None, charge_error=None):
        stack.enter_context(patch("content_factory.research_workspace.research_config", return_value=None))
        stack.enter_context(patch.object(research.transaction, "atomic", return_value=nullcontext()))
        runs = stack.enter_context(patch.object(research.AutomationRun, "objects"))
        runs.select_related.return_value.get.return_value = self.run
        runs.filter.return_value.exclude.return_value.exists.return_value = False
        stack.enter_context(patch.object(research.Organization.objects, "select_for_update"))
        runs.select_for_update.return_value.select_related.return_value.get.return_value = self.run
        stack.enter_context(patch.object(research.ResearchAutomation, "objects"))
        stack.enter_context(patch.object(research, "_discovery_payload_for_run", return_value=dict(self.payload)))
        stack.enter_context(patch("integrations.services.github_installations.resolve_user_for_actor_id", return_value=self.user))
        charge = stack.enter_context(patch.object(research, "charge_content_factory_topic_generation_for_user", side_effect=charge_error, return_value=(self.user, Obj(pk=13), 3)))
        stack.enter_context(patch.object(research, "_content_factory_balance_for_user", return_value=7))
        stack.enter_context(patch.object(marketing, "_get_config", return_value=Obj(github_repo="")))
        queue = stack.enter_context(patch.object(marketing, "_queue_content_factory_run", return_value=remote or Obj(run_id="remote-1", status="queued", run_request={}, error="")))
        track = stack.enter_context(patch.object(research, "_store_job_tracking_record"))
        refund = stack.enter_context(patch.object(research, "refund_content_factory_topic_generation_for_user"))
        return charge, queue, track, refund

    def test_scheduled_research_charges_three_once_and_uses_keyed_queue_before_setup(self):
        with ExitStack() as stack:
            charge, queue, track, refund = self.harness(stack)
            result = research.dispatch_automation_run("run-1")
        self.assertEqual(result["status"], "queued")
        charge.assert_called_once()
        payload = queue.call_args.kwargs["payload"]
        self.assertEqual((payload["roo_points_cost"], payload["roo_points_required"], payload["roo_points_action"]), (3, 3, "content_island_topic_generation"))
        self.assertTrue(payload["client_request_id"].startswith("automation-research:"))
        self.assertEqual(track.call_args.kwargs["billing_amount"], 3)
        self.assertEqual(track.call_args.kwargs["billing_ledger_id"], 13)
        self.assertEqual(track.call_args.kwargs["billing_status"], "charged")
        self.assertEqual(queue.call_args.kwargs["billing_refund_context"]["kind"], "content_island_topic_generation")
        refund.assert_not_called()

    def test_repeated_run_is_skipped_before_debit(self):
        self.run.status = AutomationRunStatus.QUEUED
        with ExitStack() as stack:
            charge, queue, _, _ = self.harness(stack)
            result = research.dispatch_automation_run("run-1")
        self.assertEqual(result["status"], "skipped")
        charge.assert_not_called()
        queue.assert_not_called()

    def test_insufficient_points_does_not_dispatch(self):
        with ExitStack() as stack:
            _, queue, _, refund = self.harness(stack, charge_error=billing.InsufficientRooPointsError({"message": "Need3"}))
            result = research.dispatch_automation_run("run-1")
        self.assertEqual(result["error"], "insufficient_roo_points")
        queue.assert_not_called()
        refund.assert_not_called()

    def test_ambiguous_keyed_dispatch_keeps_charge_and_canonical_recovery_context(self):
        remote = Obj(run_id="dispatch-key", status="blocked", run_request={"dispatch_pending_resolution": True}, error="Checking dispatch")
        with ExitStack() as stack:
            _, queue, track, refund = self.harness(stack, remote=remote)
            result = research.dispatch_automation_run("run-1")
        self.assertEqual(result["status"], "queued")
        self.assertEqual(track.call_args.kwargs["billing_status"], "charged")
        refund.assert_not_called()

    def test_failed_queue_reuses_canonical_refund_instead_of_refunding_twice(self):
        with ExitStack() as stack:
            _, _, track, refund = self.harness(stack, remote=Obj(run_id="dispatch-key", status="blocked", run_request={}, error="Unavailable"))
            result = research.dispatch_automation_run("run-1")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(track.call_args.kwargs["billing_status"], "refunded")
        refund.assert_not_called()

    def test_terminal_research_refund_uses_recorded_three_not_article_price(self):
        job = Obj(client_request_id="research-key", billing_status="charged", billing_amount=3,
            request_meta={"roo_points_action": "content_island_topic_generation", "requested_topic_count": 3,
                          "requested_by_slack_user_id": "mlai_user:7"}, domain="fixture.test", slack_user_id="", save=Mock())
        with patch.object(billing, "_get_existing_billed_source_job", return_value=None), \
             patch.object(billing, "_get_content_factory_user_for_job", return_value=self.user), \
             patch.object(billing, "refund_content_factory_topic_generation_for_user") as refund, \
             patch.object(billing, "_refund_content_factory_request") as article_refund:
            result = billing.maybe_auto_refund_terminal_failure(job, error_code="EMPTY_RESEARCH_RESULT", error_message="No topics")
            repeated = billing.maybe_auto_refund_terminal_failure(job, error_code="EMPTY_RESEARCH_RESULT", error_message="No topics")
        self.assertEqual(result, (True, 3))
        self.assertEqual(repeated, (False, 0))
        refund.assert_called_once()
        article_refund.assert_not_called()

    def test_empty_research_callback_refunds_and_stops_waiting_for_topic(self):
        from content_factory.models import ContentFactoryJob
        job = Obj(job_id='research-1', request_meta={'roo_points_action': 'content_island_topic_generation'},
                  billing_status='charged', save=Mock())
        self.run.status = AutomationRunStatus.QUEUED
        with patch.object(ContentFactoryJob, 'objects') as jobs, \
             patch('integrations.services.notification_adapters.normalize_notification_context', return_value={'automation_run_id': 'run-1'}), \
             patch('integrations.services.notification_adapters.resolve_automation_run', return_value=Obj(
                 automation_id='automation-1', id='run-1', request_payload={}, automation=self.automation, save=self.run.save)) as found, \
             patch.object(billing, 'maybe_auto_refund_terminal_failure', return_value=(True, 3)) as refund:
            jobs.update_or_create.return_value = (job, False)
            response = service.ContentFactoryCallbackView()._handle_topic_selection(
                {'job_id': 'research-1', 'domain': 'www.fixture.test', 'selection': {'options': []}})
        self.assertEqual((found.return_value.status, found.return_value.last_error),
                         ('failed', 'Research completed without usable topic options.'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['awaiting_confirmation'])
        self.assertEqual(job.status, 'error')
        refund.assert_called_once()


@override_settings(ROO_API_KEY="synthetic-service-key")
class WorkerArticleAdmissionTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.params = {"article_admission": "1", "domain": "fixture.test", "requested_by_slack_user_id": "mlai_user:7",
                       "delivery_mode": "content_only", "delivery_mode_confirmed": "true"}
        self.user = Obj(id=7, pk=7)

    def call(self, params=None, key=True):
        request = self.factory.get("/api/content-factory/org/config", params or self.params, **({"HTTP_X_API_KEY": "synthetic-service-key"} if key else {}))
        return service.ContentFactoryOrgConfigView.as_view()(request)

    def test_service_authentication_required_before_any_admission(self):
        with patch.object(service, "_worker_article_admission_response") as admit:
            self.assertEqual(self.call(key=False).status_code, 403)
        admit.assert_not_called()

    def test_scope_and_actor_required_without_generic_config_lookup(self):
        self.assertEqual(self.call({"article_admission": "1"}).status_code, 400)
        with patch("integrations.services.github_installations.resolve_user_for_actor_id", return_value=None):
            self.assertEqual(self.call().status_code, 403)

    def known(self, stack, **writer):
        stack.enter_context(patch("integrations.services.github_installations.resolve_user_for_actor_id", return_value=self.user))
        stack.enter_context(patch("core.actor_ids.actor_ids_for_user", return_value=["mlai_user:7"]))
        return stack.enter_context(patch("content_factory.activation.writer_context", **writer))

    def test_an_article_for_mlai_chat_is_let_in_whatever_state_the_website_is_in(self):
        with ExitStack() as stack:
            writer = self.known(stack, return_value=Obj(organization=Obj(domain="fixture.test")))
            for wanted in ({}, {"github_repo": "fixture/site", "expected_source_sha": "ABC123"}):
                response = self.call({**self.params, **wanted})
                self.assertEqual(response.status_code, 200, response.data)
                self.assertIs(response.data["articleCapabilities"]["canGeneratePortableDraft"], True)
                self.assertEqual((response.data["domain"], response.data["github_repo"], response.data["delivery_mode"]),
                                 ("fixture.test", "", "content_only"))
                self.assertEqual(response.data["expected_source_sha"], wanted.get("expected_source_sha", "").lower())
                self.assertEqual(response["Cache-Control"], "private, no-store")
            writer.assert_called_with(self.user, "fixture.test")

    def test_a_way_of_asking_from_before_is_refused(self):
        with ExitStack() as stack:
            self.known(stack, return_value=Obj(organization=Obj(domain="fixture.test")))
            for wanted in ({"delivery_mode": ""}, {"delivery_mode": "publish_code"}, {"delivery_mode_confirmed": "false"},
                           {"resolved_delivery_mode": "review_draft"}):
                with self.subTest(wanted):
                    response = self.call({**self.params, **wanted})
                    self.assertEqual((response.status_code, response.data["code"]), (409, "article_system_setup_blocked"))

    def test_somebody_who_may_not_write_for_the_startup_is_refused(self):
        with ExitStack() as stack:
            self.known(stack, side_effect=PermissionError("This founder does not own the selected startup website."))
            response = self.call()
            self.assertEqual((response.status_code, response.data["code"]), (403, "article_admission_owner_invalid"))
            # Somebody who names an actor that isn't theirs.
            with patch("core.actor_ids.actor_ids_for_user", return_value=["mlai_user:8"]):
                self.assertEqual(self.call().data["code"], "article_admission_actor_invalid")


class BillingActorWithoutSlackTests(SimpleTestCase):
    """Founders who picked email or WhatsApp often never linked Slack."""

    def automation(self, *, channel_user, owner):
        return Obj(notification_channel=Obj(user=channel_user), user=owner)

    def test_slack_id_still_wins(self):
        from integrations.services.notification_adapters import automation_billing_actor_slack_id
        founder = Obj(pk=7, slack_id="U123")
        self.assertEqual(automation_billing_actor_slack_id(self.automation(channel_user=founder, owner=None)), "U123")

    @override_settings(DAILY_RESEARCH_BILL_WITHOUT_SLACK_ENABLED=True)
    def test_founder_without_slack_bills_their_mlai_account(self):
        from integrations.services.notification_adapters import automation_billing_actor_slack_id
        founder = Obj(pk=7, slack_id="")
        self.assertEqual(automation_billing_actor_slack_id(self.automation(channel_user=founder, owner=None)), "mlai_user:7")
        self.assertEqual(automation_billing_actor_slack_id(self.automation(channel_user=None, owner=founder)), "mlai_user:7")

    @override_settings(DAILY_RESEARCH_BILL_WITHOUT_SLACK_ENABLED=False)
    def test_kill_switch_keeps_slack_only_billing(self):
        from integrations.services.notification_adapters import automation_billing_actor_slack_id
        founder = Obj(pk=7, slack_id="")
        self.assertEqual(automation_billing_actor_slack_id(self.automation(channel_user=founder, owner=None)), "")

    def test_no_user_has_no_billing_actor(self):
        from integrations.services.notification_adapters import automation_billing_actor_slack_id
        self.assertEqual(automation_billing_actor_slack_id(self.automation(channel_user=None, owner=None)), "")


class OneOffResearchScheduleTests(SimpleTestCase):
    """Manual feedback can update engagement without clearing or enabling any schedule."""

    def test_decline_and_undo_preserve_active_and_paused_schedules(self):
        from . import models, topic_feedback
        from integrations.services import daily_research_policy as policy

        for reason in ("three_unanswered_days", "insufficient_points", "user_paused", None):
            with self.subTest(reason=reason), ExitStack() as stack:
                before = {"paused_at": "2026-11-01", "pause_reason": reason, "points_required": 10} if reason else {}
                status = "paused" if reason else "active"
                automation = Obj(status=status, metadata={"daily_research": dict(before)},
                                 next_run="2026-12-30", save=Mock())
                stack.enter_context(patch.object(policy.transaction, "atomic", return_value=nullcontext()))
                automations = stack.enter_context(patch.object(models.ResearchAutomation, "objects"))
                automations.select_for_update.return_value.filter.return_value = [automation]
                settings = stack.enter_context(patch.object(models.OrganizationContentConfig, "objects"))
                slots = stack.enter_context(patch.object(models.AutomationRun, "objects"))
                feedback = stack.enter_context(patch.object(models.TopicFeedback, "objects"))
                feedback.filter.return_value.first.return_value = None
                feedback.create.return_value = Obj(restored_at=None, save=Mock())
                saved, _ = topic_feedback.record_topic_feedback.__wrapped__(Obj(pk=9), keyword="An idea")
                topic_feedback.restore_topic_feedback.__wrapped__(saved)
                memory = dict(automation.metadata["daily_research"])
                self.assertTrue(memory.pop("last_engaged_at"))
                self.assertEqual((memory, automation.status, automation.next_run), (before, status, "2026-12-30"))
                settings.filter.assert_not_called()
                slots.filter.assert_not_called()

    def test_free_adoption_records_a_preference_without_resuming_automation(self):
        from . import island_research, island_selection, models, research_workspace
        from workflow_runs.models import ContentFactoryRun
        from organizations.models import Organization

        run = Obj(pk=91, run_id="theme-search", result={}, save=Mock())
        org = Obj(pk=9)
        proposal = {"id": "one", "pillar_keyword": "shade loving herbs", "proposal_ids": ["one"],
                    "keywords": [{"keyword": "shade loving herbs"}]}
        with ExitStack() as stack:
            stack.enter_context(patch("django.db.transaction.atomic", return_value=nullcontext()))
            stack.enter_context(patch.object(Organization, "objects"))
            stack.enter_context(patch.object(ContentFactoryRun, "objects")).select_for_update.return_value.get.return_value = run
            stack.enter_context(patch.object(research_workspace, "require_current_research"))
            stack.enter_context(patch.object(island_selection, "selected_proposals", return_value=[proposal]))
            stack.enter_context(patch.object(island_selection, "selection_runs"))
            stack.enter_context(patch.object(island_selection, "group_proposals", return_value=[[proposal]]))
            stack.enter_context(patch.object(island_selection, "combine_proposals", return_value=proposal))
            stack.enter_context(patch.object(models.ContentIsland, "objects")).filter.return_value.first.return_value = None
            stack.enter_context(patch.object(island_research, "adopt_researched_island",
                                             return_value=(Obj(slug="herbs", origin="manual"), True)))
            engagement = stack.enter_context(patch("integrations.services.daily_research_policy.record_engagement"))
            island_selection.adopt_selection(org, run, ["one"])
            self.assertEqual(run.result[island_selection.STATE_KEY]["selected_ids"], ["one"])
            engagement.assert_called_once_with(org, resume=False)
