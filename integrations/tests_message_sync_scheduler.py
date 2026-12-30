"""Synthetic PostgreSQL transaction, fairness and crash-recovery regressions."""
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from django.db import IntegrityError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from integrations.models import BridgeApiBudget, BridgeSyncInbox, BridgeSyncJob, BridgeSyncState, CommunityBridgeChannel
from integrations.services.message_sync import runner
from integrations.services.message_sync.inbox import claim_inbox, enqueue_slack_callback, process_inbox_once
from integrations.services.message_sync.member_history import MemberHistoryDeferred
from integrations.services.message_sync.scheduler import (
    BudgetDeferred, LeaseLost, claim_job, fail_job, finish_job, schedule_job,
)


from integrations.services.message_sync.budgets import admit_request, record_cooldown


class SyncSchedulerTests(TransactionTestCase):
    def state(self, channel, workspace="T1"):
        public = CommunityBridgeChannel.objects.create(
            slack_workspace_id=workspace, slack_channel_id=channel,
            destination_platform="buzz", destination_workspace_id="test.invalid",
            destination_channel_id=f"fixture-{channel}",
        )
        return BridgeSyncState.objects.create(public_channel=public, workspace_id=workspace, source_channel_id=channel)

    def concurrent(self, operation):
        barrier = Barrier(2)
        def run():
            connections.close_all()
            try:
                barrier.wait(timeout=5)
                return operation()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(lambda _: run(), range(2)))

    def test_database_requires_exactly_one_owner(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            BridgeSyncState.objects.create(workspace_id="T1", source_channel_id="C1")

    def test_busy_conversation_and_workspace_cannot_starve_other_users(self):
        a = self.state("A", "busy")
        b = self.state("B", "busy")
        c = self.state("C", "quiet")
        for state in (a, b, c):
            schedule_job(state, "head")
        sequence = []
        for _ in range(6):
            lease = claim_job()
            sequence.append(lease.state_id)
            finish_job(lease, checkpoint={})
        self.assertEqual(sequence, [a.pk, c.pk, b.pk, c.pk, a.pk, c.pk])

    def test_repair_cannot_preempt_due_verification_or_run_during_its_lease(self):
        waiting, other = self.state("CLIVE"), self.state("COTHER")
        schedule_job(waiting, "archive")
        schedule_job(waiting, "head")
        schedule_job(waiting, "authority")
        schedule_job(other, "head")
        kinds = ["head", "archive", "thread"]
        self.assertEqual(claim_job(kinds=kinds, prefer_import=True).state_id, other.pk)
        self.assertIsNone(claim_job(kinds=kinds))
        lease = claim_job(kinds=["authority"])
        self.assertEqual(lease.state_id, waiting.pk)
        self.assertIsNone(claim_job(kinds=kinds))
        fail_job(lease, error_code="budget", retry_after=20)
        self.assertIsNone(claim_job(kinds=["authority"]))
        self.assertEqual(claim_job(kinds=kinds).state_id, waiting.pk)

    def test_verification_failure_cannot_overwrite_history_progress(self):
        state = self.state("CLIVE")
        state.verified_ranges = {"head": {"classification": "accessible_range"}}
        state.last_error_code = "history_incomplete"
        state.save()
        schedule_job(state, "authority")
        lease = claim_job(kinds=["authority"])
        fail_job(lease, error_code="provider_error")
        state.refresh_from_db()
        self.assertEqual(state.verified_ranges, {"head": {"classification": "accessible_range"}})
        self.assertEqual(state.last_error_code, "history_incomplete")
        self.assertIsNone(state.last_successful_scan_at)
        self.assertEqual(state.jobs.get(kind="authority").attempts, 1)

    def test_live_deliveries_cannot_starve_history_and_many_threads_cannot_starve_head(self):
        state = self.state("busy")
        schedule_job(state, "head")
        schedule_job(state, "archive")
        for i in range(20):
            schedule_job(state, "thread", source_object_key=f"1700000000.{i:06d}")
        kinds = []
        for _ in range(9):
            # A separate live-delivery lane continually uses this conversation.
            BridgeSyncState.objects.filter(pk=state.pk).update(last_served_at=timezone.now())
            lease = claim_job()
            kinds.append(lease.kind)
            finish_job(lease, checkpoint={})
        self.assertEqual(kinds, ["head", "archive", "thread"] * 3)

    @override_settings(MESSAGE_SYNC_ENABLED=True)
    def test_authority_hold_rotates_to_the_next_room_with_other_threads_due(self):
        blocked = self.state("CBLOCKED")
        ready = self.state("CREADY")
        thread = schedule_job(blocked, "thread", source_object_key="1700000000.000001")
        schedule_job(blocked, "thread", source_object_key="1700000000.000002")
        head = schedule_job(ready, "head")
        checkpoint = {"cursor": "resume-here"}
        BridgeSyncJob.objects.filter(pk=thread.pk).update(checkpoint=checkpoint)

        with patch.object(runner, "public_page", side_effect=MemberHistoryDeferred(60)):
            self.assertEqual(runner.process_history_once(seed=False), 0)

        thread.refresh_from_db()
        self.assertEqual(thread.last_error_code, "MemberHistoryDeferred")
        self.assertEqual(thread.checkpoint, checkpoint)
        self.assertEqual((thread.attempts, thread.backoff_seconds), (0, 60))
        self.assertIsNone(thread.lease_token)
        self.assertIsNone(thread.lease_expires_at)
        self.assertIsNotNone(thread.last_served_at)
        self.assertEqual(claim_job().job_id, head.pk)

    @override_settings(MESSAGE_SYNC_ENABLED=True)
    def test_history_quota_deferral_preserves_prior_turn_and_retry_delay(self):
        job = schedule_job(self.state("CQUOTA"), "head")
        prior = timezone.now() - timedelta(minutes=10)
        BridgeSyncJob.objects.filter(pk=job.pk).update(last_served_at=prior)
        for error in (BudgetDeferred(3, before_request_method="conversations.info"), BudgetDeferred(60)):
            with self.subTest(delay=error.retry_after):
                start = timezone.now()
                BridgeSyncJob.objects.filter(pk=job.pk).update(due_at=start)
                with patch.object(runner, "public_page", side_effect=error):
                    self.assertEqual(runner.process_history_once(seed=False), 0)
                job.refresh_from_db()
                self.assertEqual(job.last_served_at, prior)
                self.assertEqual(job.attempts, 0)
                self.assertEqual(job.backoff_seconds, error.retry_after)
                self.assertGreaterEqual(job.due_at, start + timedelta(seconds=error.retry_after))

    def test_two_workers_cannot_claim_different_jobs_in_one_conversation(self):
        state = self.state("A")
        schedule_job(state, "head")
        schedule_job(state, "thread", source_object_key="1700000000.000001")
        claims = self.concurrent(claim_job)
        self.assertEqual(sum(item is not None for item in claims), 1)

    def test_expired_worker_cannot_overwrite_replacement_checkpoint(self):
        schedule_job(self.state("A"), "head")
        old = claim_job()
        BridgeSyncJob.objects.filter(pk=old.job_id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        replacement = claim_job()
        finish_job(replacement, checkpoint={"cursor": "next"}, delay_seconds=60)
        with self.assertRaises(LeaseLost):
            finish_job(old, checkpoint={"cursor": "stale"})
        self.assertEqual(BridgeSyncJob.objects.get(pk=old.job_id).checkpoint, {"cursor": "next"})

    def test_revoked_authority_rejects_a_previously_claimed_page(self):
        state = self.state("A")
        schedule_job(state, "head")
        lease = claim_job()
        CommunityBridgeChannel.objects.filter(pk=state.public_channel_id).update(enabled=False)
        with self.assertRaises(LeaseLost):
            finish_job(lease, checkpoint={})

    def test_thread_job_keeps_checkpoint_and_recurs_after_completion(self):
        state = self.state("A")
        job = schedule_job(state, "thread", source_object_key="1700000000.000001")
        lease = claim_job()
        finish_job(lease, checkpoint={"oldest": "1700000000.000001"}, delay_seconds=3600, complete=True)
        same = schedule_job(state, "thread", source_object_key="1700000000.000001")
        self.assertEqual(job.pk, same.pk)
        self.assertEqual(same.checkpoint, {"oldest": "1700000000.000001"})
        self.assertIsNotNone(same.completed_at)
        self.assertIsNone(claim_job())

    def test_checkpoints_reject_message_bodies(self):
        schedule_job(self.state("A"), "head")
        with self.assertRaises(ValueError):
            finish_job(claim_job(), checkpoint={"text": "private body"})

    def test_provider_budget_and_cooldown_survive_an_outer_message_rollback(self):
        kwargs = dict(app_id="A1", workspace_id="T1", method="conversations.history")
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                admit_request(**kwargs, interval_seconds=60)
                record_cooldown(**kwargs, retry_after=180)
                raise RuntimeError("message transaction rolled back")
        with self.assertRaises(BudgetDeferred) as result:
            admit_request(**kwargs, interval_seconds=60)
        self.assertGreaterEqual(result.exception.retry_after, 179)

    def test_admission_is_shared_across_workers_and_method_cooldown_is_durable(self):
        kwargs = dict(app_id="A1", workspace_id="T1", method="conversations.history", interval_seconds=60)
        def attempt():
            try:
                admit_request(**kwargs)
                return True
            except BudgetDeferred:
                return False
        self.assertEqual(sorted(self.concurrent(attempt)), [False, True])
        record_cooldown(app_id="A1", workspace_id="T1", method="conversations.history", retry_after=180)
        with self.assertRaises(BudgetDeferred) as result:
            admit_request(**kwargs)
        self.assertGreaterEqual(result.exception.retry_after, 179)
        admit_request(**{**kwargs, "workspace_id": "T2"})
        admit_request(**{**kwargs, "method": "conversations.replies"})
        self.assertEqual(BridgeApiBudget.objects.count(), 3)

    def test_priority_callers_contend_on_one_real_provider_gate(self):
        kwargs = dict(app_id="A1", workspace_id="T1", method="conversations.history", interval_seconds=60)

        def attempt():
            try:
                admit_request(**kwargs, priority="foreground")
                return True
            except BudgetDeferred:
                return False

        self.assertEqual(sorted(self.concurrent(attempt)), [False, True])
        self.assertEqual(BridgeApiBudget.objects.count(), 2)
        self.assertTrue(BridgeApiBudget.objects.get(method="priority:conversations.history").cooldown_until > timezone.now())
        with self.assertRaises(BudgetDeferred):
            admit_request(**kwargs, priority="background")

    def test_deferred_foreground_demand_survives_outer_rollback_and_limits_background(self):
        scope = dict(app_id="A1", workspace_id="T1", method="conversations.history")
        admit_request(**scope, interval_seconds=60, priority="background")
        with self.assertRaises(BudgetDeferred):
            with transaction.atomic():
                admit_request(**scope, interval_seconds=60, priority="foreground")
        demand = BridgeApiBudget.objects.get(method="priority:conversations.history")
        self.assertGreater(demand.cooldown_until, timezone.now() + timedelta(seconds=110))

        # Advance only the provider gate; do not sleep or mock PostgreSQL time.
        expired = timezone.now() - timedelta(seconds=1)
        BridgeApiBudget.objects.filter(**scope).update(next_admitted_at=expired)
        admit_request(**scope, interval_seconds=60, priority="background")
        demand.refresh_from_db()
        background_due = demand.next_admitted_at
        self.assertGreater(background_due, timezone.now() + timedelta(seconds=110))
        BridgeApiBudget.objects.filter(**scope).update(next_admitted_at=expired)
        with self.assertRaises(BudgetDeferred):
            admit_request(**scope, interval_seconds=60, priority="background")
        # Foreground can use the free provider turn despite the local BG gate.
        admit_request(**scope, interval_seconds=60, priority="foreground")
        demand.refresh_from_db()
        self.assertEqual(demand.next_admitted_at, background_due)

    def test_priority_upsert_never_shortens_existing_demand_and_idle_budget_is_borrowed(self):
        scope = dict(app_id="A1", workspace_id="T1", method="conversations.history")
        admit_request(**scope, interval_seconds=60, priority="foreground")
        demand = BridgeApiBudget.objects.get(method="priority:conversations.history")
        later = timezone.now() + timedelta(minutes=10)
        BridgeApiBudget.objects.filter(pk=demand.pk).update(cooldown_until=later)
        BridgeApiBudget.objects.filter(**scope).update(next_admitted_at=timezone.now() - timedelta(seconds=1))
        admit_request(**scope, interval_seconds=60, priority="foreground")
        demand.refresh_from_db()
        self.assertEqual(demand.cooldown_until, later)

        expired = timezone.now() - timedelta(seconds=1)
        BridgeApiBudget.objects.filter(**scope).update(next_admitted_at=expired)
        BridgeApiBudget.objects.filter(pk=demand.pk).update(cooldown_until=expired, next_admitted_at=later)
        admit_request(**scope, interval_seconds=60, priority="background")

    def test_provider_cooldown_applies_to_both_priorities_and_preserves_scope(self):
        scope = dict(app_id="A1", workspace_id="T1", method="conversations.history")
        record_cooldown(**scope, retry_after=180)
        until = BridgeApiBudget.objects.get(**scope).cooldown_until
        record_cooldown(**scope, retry_after=1)
        for priority in ("foreground", "background"):
            with self.subTest(priority=priority), self.assertRaises(BudgetDeferred) as deferred:
                admit_request(**scope, interval_seconds=60, priority=priority)
            self.assertGreater(deferred.exception.retry_after, 170)
        self.assertEqual(BridgeApiBudget.objects.get(**scope).cooldown_until, until)
        for change in ({"app_id": "A2"}, {"workspace_id": "T2"}, {"method": "conversations.replies"}):
            admit_request(**{**scope, **change}, interval_seconds=60, priority="foreground")

    def test_optional_public_wake_skips_busy_state_and_job_rows(self):
        from integrations.services.message_sync.head_repair import defer_public_target_wake

        authority = SimpleNamespace(workspace_id="T1", scopes={"channels:history"})
        for locked_model in (BridgeSyncState, BridgeSyncJob):
            with self.subTest(locked_model=locked_model.__name__):
                state = self.state(locked_model.__name__)
                job = schedule_job(state, "head")
                original_due = timezone.now() + timedelta(minutes=15)
                BridgeSyncJob.objects.filter(pk=job.pk).update(due_at=original_due)
                target = SimpleNamespace(kind="public_channel", slack_id=state.source_channel_id,
                                         channel_id=state.public_channel.destination_channel_id,
                                         read_scope="channels:history")

                def foreground_hint():
                    connections.close_all()
                    try:
                        with transaction.atomic():
                            defer_public_target_wake(authority, [target])
                    finally:
                        connections.close_all()

                blocked = False
                with ThreadPoolExecutor(max_workers=1) as pool, patch(
                    "integrations.services.message_sync.head_repair.logger.warning"
                ) as warning:
                    with transaction.atomic():
                        locked_id = state.pk if locked_model is BridgeSyncState else job.pk
                        locked_model.objects.select_for_update().get(pk=locked_id)
                        pending = pool.submit(foreground_hint)
                        try:
                            pending.result(timeout=5)
                        except TimeoutError:
                            blocked = True
                    pending.result(timeout=5)
                    warning.assert_not_called()
                self.assertFalse(blocked, "Optional wake waited for a busy database row")
                job.refresh_from_db()
                self.assertEqual(job.due_at, original_due)
                state.refresh_from_db()
                self.assertEqual("wake_requested_at" in state.head_cursor, locked_model is BridgeSyncJob)


class SyncInboxTests(TransactionTestCase):
    def payload(self):
        return {"api_app_id": "A1", "team_id": "T1", "event_id": "E1", "type": "event_callback",
                "event": {"type": "message", "channel": "D1", "text": "private synthetic body"}}

    def test_encrypted_receipt_deduplicates_and_clears_body_only_after_success(self):
        first = enqueue_slack_callback(self.payload())
        duplicate = enqueue_slack_callback(self.payload())
        self.assertEqual(first["receipt_id"], duplicate["receipt_id"])
        with connection.cursor() as cursor:
            cursor.execute("SELECT encrypted_payload FROM bridge_sync_inbox")
            stored = cursor.fetchone()[0]
        self.assertNotIn("private synthetic body", stored)
        self.assertTrue(stored.startswith("mlai-enc:v1:"))
        with patch('integrations.services.slack_dm_mirror.ingest_slack_dm_event', return_value={"status": "enqueued"}):
            self.assertEqual(process_inbox_once(), 1)
        row = BridgeSyncInbox.objects.get()
        self.assertEqual(row.status, "completed")
        self.assertEqual(row.encrypted_payload, "")
        self.assertEqual(enqueue_slack_callback(self.payload())["status"], "duplicate")

    def test_crash_rolls_back_downstream_writes_and_retries_original_ciphertext(self):
        enqueue_slack_callback(self.payload())
        def fail(payload):
            CommunityBridgeChannel.objects.create(slack_channel_id="crash", destination_platform="buzz")
            raise RuntimeError("private synthetic body must never enter error metadata")
        with patch('integrations.services.slack_dm_mirror.ingest_slack_dm_event', side_effect=fail):
            self.assertEqual(process_inbox_once(), 0)
        self.assertEqual(CommunityBridgeChannel.objects.count(), 0)
        row = BridgeSyncInbox.objects.get()
        self.assertEqual(json.loads(row.encrypted_payload), self.payload())
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.last_error_code, "RuntimeError")

    def test_abandoned_claim_can_be_recovered_without_a_second_receipt(self):
        enqueue_slack_callback(self.payload())
        old = claim_inbox()
        self.assertIsNone(claim_inbox())
        BridgeSyncInbox.objects.update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        replacement = claim_inbox()
        self.assertEqual(old[0], replacement[0])
        self.assertNotEqual(old[1], replacement[1])


class PublicDeliveryLeaseTests(TransactionTestCase):
    state = SyncSchedulerTests.state

    def enqueue(self, channel, key):
        from integrations.services.community_bridge.store import ingest_inbound_event
        return ingest_inbound_event(source_platform="slack", receipt_key=key,
            source_channel_id=channel, event_type="message", raw_payload={}, normalized_event={
                "delivery_type": "create", "source_channel_id": channel, "source_message_id": key,
                "source_author_id": "U1", "source_author_display_name": "Fixture", "text": "fixture", "attachments": [],
            })["delivery_id"]

    @override_settings(MESSAGE_SYNC_ENABLED=True)
    def test_long_outage_keeps_retryable_delivery_after_legacy_attempt_limit(self):
        from integrations.models import CommunityBridgeDelivery
        from integrations.services.community_bridge.store import mark_delivery_retry
        from integrations.services.message_sync.delivery import claim_public, delivery_context
        self.state("A")
        row_id = self.enqueue("A", "1700000000.000001")
        CommunityBridgeDelivery.objects.filter(pk=row_id).update(attempts=32_767)
        claim = claim_public(1)[0]
        with delivery_context(claim):
            mark_delivery_retry(delivery_id=row_id, error_text="temporary outage")
        row = CommunityBridgeDelivery.objects.get(pk=row_id)
        self.assertEqual((row.status, row.attempts), ("failed", 32_767))
        self.assertIsNone(row.lease_token)
        CommunityBridgeDelivery.objects.filter(pk=row_id).update(available_at=timezone.now())
        retry = claim_public(1)[0]
        with delivery_context(retry):
            mark_delivery_retry(delivery_id=row_id, error_text="permanent rejection", permanent=True)
        self.assertEqual(CommunityBridgeDelivery.objects.get(pk=row_id).status, "dead")

    @override_settings(MESSAGE_SYNC_ENABLED=True)
    def test_archive_delay_does_not_discard_child_waiting_for_parent(self):
        from integrations.models import CommunityBridgeDelivery
        from integrations.services.community_bridge.store import mark_delivery_waiting_for_parent
        from integrations.services.message_sync.delivery import claim_public, delivery_context
        self.state("A")
        row_id = self.enqueue("A", "1700000000.000001")
        CommunityBridgeDelivery.objects.filter(pk=row_id).update(
            dependency_attempts=32_767, dependency_first_seen_at=timezone.now()-timedelta(days=14),
        )
        claim = claim_public(1)[0]
        with delivery_context(claim):
            mark_delivery_waiting_for_parent(delivery_id=row_id, parent_message_id="1700000000.000000")
        row = CommunityBridgeDelivery.objects.get(pk=row_id)
        self.assertEqual((row.status, row.dependency_attempts), ("waiting_parent", 32_767))
        self.assertIsNone(row.lease_token)

    def test_busy_channel_claims_only_one_slot_and_other_channel_gets_a_turn(self):
        from integrations.services.message_sync.delivery import claim_public
        a = self.state("A")
        b = self.state("B")
        self.enqueue("A", "1700000000.000001")
        self.enqueue("A", "1700000000.000002")
        self.enqueue("B", "1700000000.000003")
        claims = claim_public(10)
        self.assertEqual([item["channel_id"] for item in claims], [a.public_channel_id, b.public_channel_id])

    def test_old_worker_cannot_complete_or_fail_a_reclaimed_delivery(self):
        from integrations.models import CommunityBridgeDelivery
        from integrations.services.community_bridge.store import complete_delivery, mark_delivery_retry
        from integrations.services.message_sync.delivery import claim_public, delivery_context, recover_public_leases
        self.state("A")
        row_id = self.enqueue("A", "1700000000.000001")
        old = claim_public(1)[0]
        CommunityBridgeDelivery.objects.filter(pk=row_id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(recover_public_leases(), 1)
        new = claim_public(1)[0]
        with delivery_context(old):
            with self.assertRaises(LeaseLost):
                complete_delivery(delivery_id=row_id)
            with self.assertRaises(LeaseLost):
                mark_delivery_retry(delivery_id=row_id, error_text="old failure")
        self.assertEqual(CommunityBridgeDelivery.objects.get(pk=row_id).status, "processing")
        with delivery_context(new):
            complete_delivery(delivery_id=row_id)
        self.assertEqual(CommunityBridgeDelivery.objects.get(pk=row_id).status, "completed")

    def test_shared_budget_wait_does_not_consume_delivery_attempts(self):
        from integrations.models import CommunityBridgeDelivery
        from integrations.services.community_bridge.store import defer_delivery
        from integrations.services.message_sync.delivery import claim_public, delivery_context
        state = self.state("A")
        row_id = self.enqueue("A", "1700000000.000001")
        claim = claim_public(1)[0]
        with delivery_context(claim):
            defer_delivery(delivery_id=row_id, retry_after=60)
        row = CommunityBridgeDelivery.objects.get(pk=row_id)
        self.assertEqual(row.attempts, 0)
        self.assertEqual(row.status, "pending")
        self.assertIsNone(row.lease_token)
        self.assertIsNone(row.lease_expires_at)
        state.refresh_from_db()
        self.assertIsNone(state.last_served_at)

    def test_old_failure_after_replacement_completed_cannot_reopen_the_row(self):
        from integrations.models import CommunityBridgeDelivery
        from integrations.services.community_bridge.store import complete_delivery, mark_delivery_retry
        from integrations.services.message_sync.delivery import claim_public, delivery_context, recover_public_leases
        self.state("A")
        row_id = self.enqueue("A", "1700000000.000001")
        old = claim_public(1)[0]
        CommunityBridgeDelivery.objects.filter(pk=row_id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        recover_public_leases()
        new = claim_public(1)[0]
        with delivery_context(new):
            complete_delivery(delivery_id=row_id)
        with delivery_context(old), self.assertRaises(LeaseLost):
            mark_delivery_retry(delivery_id=row_id, error_text="late failure")
        self.assertEqual(CommunityBridgeDelivery.objects.get(pk=row_id).status, "completed")

    def test_delayed_older_edit_is_superseded_by_a_completed_newer_revision(self):
        from integrations.models import CommunityBridgeDelivery
        from integrations.services.message_sync.delivery import supersede_stale_mutation
        state = self.state("A")
        fields = dict(channel_id=state.public_channel_id, source_platform="slack", target_platform="buzz",
                      source_channel_id="A", source_message_id="1700000000.000001", delivery_type="edit", available_at=timezone.now())
        old = CommunityBridgeDelivery.objects.create(**fields, source_revision="1700000001.000001")
        CommunityBridgeDelivery.objects.create(**fields, source_revision="1700000001.000002", status="completed")
        self.assertTrue(supersede_stale_mutation(old.pk))
        old.refresh_from_db()
        self.assertEqual(old.status, "completed")

    def test_delete_wins_over_a_newer_edit_in_both_delivery_orders(self):
        from integrations.models import CommunityBridgeDelivery, CommunityBridgeMessageLink
        from integrations.services.message_sync.delivery import supersede_stale_mutation

        state = self.state("A")
        fields = dict(
            channel_id=state.public_channel_id, source_platform="slack",
            source_channel_id="A", source_message_id="1700000000.000001",
        )
        edit = CommunityBridgeDelivery.objects.create(
            **fields, target_platform="buzz", target_channel_id="room",
            delivery_type="edit", source_revision="1700000001.000002",
            status="completed", available_at=timezone.now(),
        )
        delete = CommunityBridgeDelivery.objects.create(
            **fields, target_platform="buzz", target_channel_id="room",
            delivery_type="delete", source_revision="1700000001.000001",
            available_at=timezone.now(),
        )
        self.assertFalse(supersede_stale_mutation(delete.pk))
        edit.status = "pending"
        edit.save(update_fields=["status"])
        CommunityBridgeMessageLink.objects.create(
            **fields, destination_platform="buzz", destination_channel_id="room",
            destination_message_id="a" * 64, destination_deleted_at=timezone.now(),
        )
        self.assertTrue(supersede_stale_mutation(edit.pk))
        edit.refresh_from_db()
        self.assertEqual(edit.status, "completed")
