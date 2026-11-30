"""Projection, trigger and worker contracts without a database or network."""

from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
from io import StringIO
import json
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from crm.community_optins import schedule_community_optin_sync, sync_community_optins


NOW = datetime(2026, 11, 9, tzinfo=timezone.utc)


class ProjectionTests(SimpleTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.profiles = stack.enter_context(patch("crm.community_optins.CommunityMemberProfile.objects"))
        self.contacts = stack.enter_context(patch("crm.community_optins.Contact.objects"))
        self.bans = stack.enter_context(patch("crm.community_optins.AccountBan.objects"))
        self.events = stack.enter_context(patch("crm.community_optins.ContactConsentEvent.objects"))
        self.audit = stack.enter_context(patch("crm.community_optins.CrmAuditEvent.objects"))
        stack.enter_context(patch("crm.community_optins.transaction.atomic", side_effect=lambda: nullcontext()))
        self.rollback = stack.enter_context(patch("crm.community_optins.transaction.set_rollback"))
        self.consent = stack.enter_context(patch("crm.community_optins.current_consent"))
        self.opted_in = stack.enter_context(patch("crm.community_optins.contact_is_opted_in"))
        self.withdraw = stack.enter_context(patch("crm.listmonk_sync.record_email_opt_out"))
        self.bans.filter.return_value.exists.return_value = False
        self.profiles.select_related.return_value.filter.return_value.order_by.return_value.iterator.return_value = []
        self.profiles.select_related.return_value.filter.return_value.filter.return_value.order_by.return_value.iterator.return_value = []
        self.contacts.filter.return_value.select_related.return_value.order_by.return_value = []
        self.contacts.filter.return_value.select_related.return_value.filter.return_value.order_by.return_value = []
        self.profile = SimpleNamespace(pk=4, user_id=7, first_name="Example", last_name="Member", city="Perth",
                                       user=SimpleNamespace(email="member@example.test"))
        self.evidence = SimpleNamespace(pk=9, created_at=NOW, policy_version="synthetic")
        self.consent.return_value = self.evidence

    def project(self, contact, *, scoped=False, dry_run=False, created=False):
        profiles = self.profiles.select_related.return_value.filter.return_value
        if scoped:
            profiles = profiles.filter.return_value
        profiles.order_by.return_value.iterator.return_value = [self.profile]
        self.contacts.select_for_update.return_value.get_or_create.return_value = (contact, created)
        return sync_community_optins(user_id=7 if scoped else None, dry_run=dry_run)

    def contact(self, **values):
        return SimpleNamespace(email_status="active", marketing_consent=values.pop("marketing_consent", "unknown"),
                               user_id=values.pop("user_id", None), first_name="", last_name="", city="",
                               save=Mock(), **values)

    def test_current_optin_projects_blank_fields_and_original_evidence_without_delivery(self):
        contact = self.contact()
        result = self.project(contact)
        self.assertEqual(result, {"consent_granted": 1, "updated": 1})
        self.assertEqual((contact.user_id, contact.first_name, contact.city), (7, "Example", "Perth"))
        self.assertEqual(contact.marketing_consent_source, "community_onboarding:9")
        self.assertEqual(contact.marketing_consent_at, NOW)
        event = self.events.create.call_args.kwargs
        self.assertEqual(event["occurred_at"], NOW)
        self.assertEqual(event["detail"]["policy_version"], "synthetic")
        self.withdraw.assert_not_called()

    def test_withdrawal_or_undeliverable_status_allows_link_but_never_regrants(self):
        contact = self.contact(marketing_consent="withdrawn")
        self.assertEqual(self.project(contact), {"updated": 1})
        self.assertEqual((contact.user_id, contact.marketing_consent), (7, "withdrawn"))
        for status in ("unsubscribed", "bounced", "complained"):
            contact = self.contact()
            contact.email_status = status
            self.assertEqual(self.project(contact), {"updated": 1})
            self.assertEqual((contact.user_id, contact.email_status, contact.marketing_consent),
                             (7, status, "unknown"))
        self.events.create.assert_not_called()

    def test_other_account_link_is_never_overwritten(self):
        contact = self.contact(user_id=99)
        self.assertEqual(self.project(contact), {"suppressed": 1})
        contact.save.assert_not_called()
        self.events.create.assert_not_called()

    def test_existing_profile_fields_remain_contact_owned(self):
        contact = self.contact(marketing_consent="granted", user_id=7)
        contact.first_name, contact.last_name, contact.city = "Reviewed", "Contact", "Sydney"
        self.assertEqual(self.project(contact), {"unchanged": 1})
        self.assertEqual((contact.first_name, contact.last_name, contact.city), ("Reviewed", "Contact", "Sydney"))
        contact.save.assert_not_called()
        self.events.create.assert_not_called()

    def test_missing_marketing_consent_still_creates_contact(self):
        contact = self.contact()
        self.consent.return_value = None
        self.assertEqual(self.project(contact, created=True), {"created": 1})
        self.assertEqual((contact.user_id, contact.marketing_consent), (7, "unknown"))
        self.events.create.assert_not_called()
        self.withdraw.assert_not_called()

    def test_account_bans_do_not_create_contacts(self):
        self.bans.filter.return_value.exists.return_value = True
        self.assertEqual(self.project(self.contact()), {"suppressed": 1})
        self.contacts.select_for_update.return_value.get_or_create.assert_not_called()

    def test_scoped_reconciliation_limits_both_import_and_withdrawal(self):
        contact = self.contact(marketing_consent="granted", email="member@example.test")
        withdrawals = self.contacts.filter.return_value.select_related.return_value.filter.return_value
        withdrawals.order_by.return_value = [contact]
        self.opted_in.return_value = False
        self.assertEqual(self.project(self.contact(), scoped=True)["withdrawn"], 1)
        self.profiles.select_related.return_value.filter.return_value.filter.assert_called_once_with(user_id=7)
        self.contacts.filter.return_value.select_related.return_value.filter.assert_called_once_with(user_id=7)
        self.opted_in.assert_called_once_with(contact, include_review_hold=False)
        self.withdraw.assert_called_once_with("member@example.test", "unsubscribed",
                                              source="community_onboarding:withdrawal", now=ANY)

    def test_review_hold_does_not_withdraw_source_consent_and_dry_run_rolls_back(self):
        contact = self.contact(marketing_consent="granted")
        self.contacts.filter.return_value.select_related.return_value.order_by.return_value = [contact]
        self.opted_in.return_value = True
        self.project(self.contact(), dry_run=True)
        self.opted_in.assert_called_once_with(contact, include_review_hold=False)
        self.withdraw.assert_not_called()
        self.rollback.assert_called_once_with(True)
        self.audit.create.assert_not_called()


class WorkerTests(SimpleTestCase):
    def test_trigger_waits_for_commit_and_retries_are_left_to_periodic_sweep(self):
        with patch("crm.community_optins.transaction.on_commit") as commit, patch(
            "crm.community_optins.sync_community_optins", side_effect=RuntimeError("private provider detail")
        ) as sync, patch("crm.community_optins.logger.warning") as warning:
            schedule_community_optin_sync(7)
            sync.assert_not_called()
            commit.call_args.args[0]()
            sync.assert_called_once_with(user_id=7)
            self.assertNotIn("private provider detail", str(warning.call_args))
            self.assertIn("RuntimeError", str(warning.call_args))

    @override_settings(CRM_WARMUP_ENABLED=False, CRM_SENDING_ENABLED=False)
    def test_explicit_sweep_runs_without_warmup_or_sending(self):
        with patch("crm.management.commands.reconcile_community_optins.sync_community_optins",
                   return_value={"withdrawn": 1}) as sync:
            output = StringIO()
            call_command("reconcile_community_optins", dry_run=True, stdout=output)
            sync.assert_called_once_with(dry_run=True)
            self.assertEqual(json.loads(output.getvalue()),
                             {"status": "completed", "dry_run": True, "counts": {"withdrawn": 1}})

    def test_failed_sweep_propagates_so_worker_health_is_not_marked_successful(self):
        with patch("crm.management.commands.reconcile_community_optins.sync_community_optins",
                   side_effect=RuntimeError("synthetic")):
            with self.assertRaises(RuntimeError):
                call_command("reconcile_community_optins", stdout=StringIO())

    def test_ban_worker_is_bounded_and_reports_attempts_not_remote_acknowledgements(self):
        with patch("community_chat.management.commands.reconcile_chat_account_bans.process_account_ban_revocations",
                   return_value={"attempted": 2}) as process:
            output = StringIO()
            call_command("reconcile_chat_account_bans", limit=3, stdout=output)
            process.assert_called_once_with(limit=3)
            self.assertEqual(json.loads(output.getvalue()), {"status": "completed", "attempted": 2})
            for limit in (0, -1, 101):
                with self.assertRaises(CommandError):
                    call_command("reconcile_chat_account_bans", limit=limit, stdout=StringIO())
            process.assert_called_once()

    def test_periodic_runner_accepts_both_dedicated_commands_without_calling_other_schedulers(self):
        for command in ("reconcile_community_optins", "reconcile_chat_account_bans"):
            with patch("core.management.commands.run_periodic_command.call_command") as call, patch(
                "core.management.commands.run_periodic_command.close_old_connections"
            ), patch("core.management.commands.run_periodic_command.time.sleep", side_effect=StopIteration):
                with self.assertRaises(StopIteration):
                    call_command("run_periodic_command", command, poll_seconds=60, stdout=StringIO())
                self.assertEqual(call.call_args.args, (command,))

    def test_periodic_failure_clears_health_then_next_poll_recovers(self):
        with patch("core.management.commands.run_periodic_command.call_command",
                   side_effect=[RuntimeError("synthetic"), None]) as call, patch(
            "core.management.commands.run_periodic_command.close_old_connections"
        ), patch("core.management.commands.run_periodic_command.Path") as path, patch(
            "core.management.commands.run_periodic_command.logger.exception"
        ), patch("core.management.commands.run_periodic_command.time.sleep", side_effect=[None, StopIteration]):
            marker = path.return_value
            with self.assertRaises(StopIteration):
                call_command("run_periodic_command", "reconcile_community_optins", poll_seconds=60,
                             continue_on_error=True, health_file="/tmp/synthetic-health", stdout=StringIO())
            self.assertEqual(call.call_count, 2)
            self.assertEqual(marker.unlink.call_count, 2)
            marker.touch.assert_called_once_with()
