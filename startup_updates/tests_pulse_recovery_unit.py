"""Database-free regression checks for stale retries and interrupted collection."""

from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from startup_updates import linear_import, ops_recovery, pulse_notifications, run_queue
from startup_updates.execution import superseded
from startup_updates.tests_pulse_run_queue_unit import run


class RevisionSafety(SimpleTestCase):
    def stopped(self, base):
        stopped = run("failed", request={"update_id": 41, "base_revision": base}, resume_available=True,
                      meta={"dead_letters": [{"retryable": True, "next_retry_at": timezone.now().isoformat()}]})
        stopped.display_revisions = {(7, "41"): 30}
        stopped.letters = stopped.result["_valley_meta"]["dead_letters"]
        stopped.used = 0
        stopped.pk = 71
        return stopped

    def test_stale_attempts_never_notify_or_replace_a_publication(self):
        for base in (None, 21):
            stopped = self.stopped(base)
            self.assertTrue(superseded(stopped))
            self.assertIsNone(run_queue.automatic_retry(stopped))
            self.assertIsNone(pulse_notifications.outcome(stopped))
        fresh = self.stopped(30)
        self.assertFalse(superseded(fresh))
        self.assertTrue(run_queue.automatic_retry(fresh))

    def test_access_revocation_blocks_resumption(self):
        attempt = self.stopped(30)
        attempt.run_request.update(binding_id=17, source_connection_pins={"linear": 7})
        attempt.recovery_authorized = False
        self.assertIsNone(run_queue.automatic_retry(attempt))
        attempt.recovery_authorized = True
        self.assertTrue(run_queue.automatic_retry(attempt))

    def test_matching_saved_pin_wins_over_old_base_until_next_edit(self):
        attempt = self.stopped(21)
        attempt.run_request["saved_revisions"] = {"2026-11-01": {"revision_id": 30}}
        attempt.display_saved = {(7, "2026-11-01", 30)}
        self.assertTrue(run_queue.automatic_retry(attempt))
        attempt.display_saved.clear()
        self.assertTrue(superseded(attempt))

    def test_admission_retires_once_and_late_checkpoints_cannot_reopen(self):
        stopped = self.stopped(21)
        pending = {"step_key": "draft", "error": "timeout", "retryable": True}
        stopped.letters.append(pending.copy())
        with patch.object(ops_recovery, "recoverable_runs") as rows, patch.object(
                ops_recovery, "_write_letters") as save, patch.object(ops_recovery, "claim_execution") as claim:
            rows.return_value.select_for_update.return_value.only.return_value.annotate.return_value.filter.return_value.first.return_value = stopped
            validate = MagicMock()
            for _ in range(2):
                self.assertFalse(ops_recovery.admit_dead_letter("run-1", 5, validate)["enqueue"])
            save.assert_called_once_with(71, stopped.letters, activity=False)
            claim.assert_not_called()
            validate.assert_not_called()
        incoming = {"_valley_meta": {"dead_letters": [pending]}}
        ops_recovery.preserve_scheduler_decisions(stopped.result, incoming)
        for letter in incoming["_valley_meta"]["dead_letters"]:
            self.assertTrue(letter["resolved"])
            self.assertEqual(letter["resolution"], "superseded")


class LinearSafety(SimpleTestCase):
    def setUp(self):
        self.account = Obj(pk=7, status="syncing", organization_id=8, save=MagicMock(),
            last_synced_at=timezone.now() - timedelta(days=3), sync_cursor={"existing": "preserve"})
        self.owner = run("cancelled", organization_id=8, request={"source_connection_pins": {"linear": 7}})
        self.owner.run_id = "startup-update-owner"
        self.owner.result["_pulse_execution"] = {"token": 2}

    def test_release_only_matching_generation_and_preserve_receipts(self):
        account = self.account
        last = account.last_synced_at
        with patch.object(linear_import.transaction, "atomic", return_value=nullcontext()), patch.object(
                linear_import.ExternalServiceConnection, "objects") as rows:
            rows.select_for_update.return_value.filter.return_value.first.return_value = account
            for owner, generation in (("successor", 2), (self.owner.run_id, 3), (self.owner.run_id, 2)):
                linear_import.record(account, run_id=owner, state="collecting", generation=generation)
                linear_import.interrupt(self.owner)
                expected = "connected" if (owner, generation) == (self.owner.run_id, 2) else "syncing"
                self.assertEqual(account.status, expected)
        self.assertTrue(linear_import.describe(account)["canRetryImport"])
        self.assertEqual(account.sync_cursor["existing"], "preserve")
        self.assertEqual(account.last_synced_at, last)

    def test_stale_age_alone_cannot_clear_an_unowned_import(self):
        with patch.object(linear_import.LinearProjectSelection, "objects") as rows:
            rows.filter.return_value.order_by.return_value.values.return_value.first.return_value = None
            self.assertEqual(linear_import.describe(self.account), {"importState": "unknown", "canRetryImport": False})
        self.account.save.assert_not_called()

    def test_transient_error_is_not_a_reconnect_or_a_completed_sync(self):
        last = self.account.last_synced_at
        self.account.status = "error"
        linear_import.interrupted_page(self.account, run_id=self.owner.run_id, generation=2)
        self.assertEqual(self.account.last_synced_at, last)
        self.assertEqual(self.account.status, "connected")
        self.assertEqual(linear_import.marker(self.account)["generation"], 2)
        self.assertTrue(linear_import.describe(self.account)["canRetryImport"])

    def test_interrupted_connection_cannot_claim_readiness_or_change_inclusion(self):
        from community_chat.startups.lifecycle import source_capabilities
        from django.urls import resolve
        from community_chat.startups.views import RetryLinearImportView
        self.assertIs(resolve("/sources/linear/retry/", urlconf="community_chat.startups.urls").func.view_class,
                      RetryLinearImportView)
        source = source_capabilities({"provider": "linear", "connectionId": 7, "status": "connected",
            "importState": "interrupted", "canRetryImport": True}, preferences={"linear": True})
        self.assertFalse(source["needsReconnect"])
        self.assertFalse(source["usableForUpdates"])
        self.assertTrue(source["enabled"])
        self.assertTrue(source["canRetryImport"])

    def test_rate_limit_then_completion(self):
        linear_import.record(self.account, run_id="manual", state="waiting", manual=True, retry_after=90)
        self.assertEqual(linear_import.describe(self.account)["importState"], "rate_limited")
        self.assertFalse(linear_import.describe(self.account)["canRetryImport"])
        linear_import.record(self.account, run_id="manual", state="complete")
        self.account.status = "connected"
        self.assertEqual(linear_import.describe(self.account), {})
        self.assertEqual(self.account.sync_cursor, {"existing": "preserve"})

    def test_retry_pins_account_and_scope_without_starting_a_run(self):
        from contextlib import ExitStack
        from startup_updates.revisions import RevisionConflict

        self.account.status = "connected"
        linear_import.record(self.account, run_id=self.owner.run_id, state="interrupted")
        with ExitStack() as stack:
            stack.enter_context(patch.object(linear_import, "account_choice_required", return_value=False))
            stack.enter_context(patch.object(linear_import.ExternalServiceConnection, "objects"))
            stack.enter_context(patch.object(linear_import, "report_connection", return_value=self.account))
            runs = stack.enter_context(patch.object(linear_import.ContentFactoryRun, "objects"))
            runs.filter.return_value.exclude.return_value.exists.return_value = False
            selection = stack.enter_context(patch.object(linear_import.LinearProjectSelection, "objects"))
            projects = selection.select_for_update.return_value.filter.return_value.values_list
            projects.return_value = ["two", "one"]
            fetch = stack.enter_context(patch("integrations.services.external_connectors.sync_linear_connection_page"))
            fetch.return_value = {"has_more": True}
            kwargs = {"user": Obj(pk=99), "organization": Obj(pk=8), "connection_id": 7}
            with self.assertRaises(RevisionConflict):
                linear_import.retry_page.__wrapped__(**{**kwargs, "connection_id": 29})
            fetch.assert_not_called()
            first = linear_import.retry_page.__wrapped__(**kwargs)
            self.assertTrue(first["more"])
            self.account.status = "syncing"  # The page collector sets this before returning has_more.
            self.assertEqual(fetch.call_args.args[0].pk, 7)
            self.assertEqual(fetch.call_args.kwargs["project_ids"], ["one", "two"])
            self.assertNotEqual(fetch.call_args.kwargs["run_id"], self.owner.run_id)
            projects.return_value = ["changed"]
            with self.assertRaises(RevisionConflict):
                linear_import.retry_page.__wrapped__(**kwargs, continuation=first["continuation"])
            projects.return_value = ["two", "one"]
            next_page = linear_import.retry_page.__wrapped__(**kwargs, continuation=first["continuation"])
            self.assertNotEqual(first["continuation"], next_page["continuation"])
            with self.assertRaises(RevisionConflict):
                linear_import.retry_page.__wrapped__(**kwargs, continuation=first["continuation"])
            runs.create.assert_not_called()
            fetch.return_value = {"has_more": False}
            result = linear_import.retry_page.__wrapped__(**kwargs, continuation=next_page["continuation"])
            self.assertEqual(result["state"], "complete")
            self.assertNotIn(linear_import.KEY, self.account.sync_cursor)
