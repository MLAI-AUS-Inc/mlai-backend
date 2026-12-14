"""Repair scheduling is bounded and cannot mutate retained delivery authority."""
from datetime import timedelta
import hashlib
from io import StringIO
import json
import uuid
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from integrations.models import BridgeSyncJob, BridgeSyncState, CommunityBridgeDelivery, CommunityBridgeReceipt
from integrations.services.community_bridge.store import (
    complete_create_delivery, ingest_slack_event, mark_delivery_waiting_for_parent,
)
from integrations.tests_message_sync_member_history_phase4b import Fixture, SETTINGS


@override_settings(**SETTINGS)
class DurableRepairTests(Fixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.channel.audience = "community"
        self.channel.save()
        self.root = f"{self.now-60}.000001"

    def repair(self, **kwargs):
        output = StringIO()
        call_command("message_sync_repair", stdout=output,
            **{"workspace_id": "TTEST", "channel_id": "CROOM", **kwargs})
        return json.loads(output.getvalue())

    def test_plan_has_no_writes_or_provider_calls_even_without_existing_state(self):
        self.state.delete()
        report = self.repair(thread_ts=[self.root])
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["history_days"], 30)
        self.assertEqual([j["kind"] for j in report["jobs"]], ["head", "archive", "thread"])
        self.assertFalse(any(j["exists"] for j in report["jobs"]))
        self.assertEqual(BridgeSyncState.objects.count(), 0)
        self.assertEqual(BridgeSyncJob.objects.count(), 0)
        self.assertEqual(self.calls, [])
        self.bot.assert_not_called()

    def test_apply_is_idempotent_and_schedules_without_direct_reads_or_replay(self):
        first = self.repair(apply=True, thread_ts=[self.root, self.root])
        self.assertEqual(first["jobs"][-1]["action"], "created")
        before = list(BridgeSyncJob.objects.order_by("pk").values())
        second = self.repair(apply=True, thread_ts=[self.root])
        self.assertTrue(all(j["action"] == "preserved" for j in second["jobs"]))
        self.assertEqual(list(BridgeSyncJob.objects.order_by("pk").values()), before)
        self.assertEqual(self.calls, [])
        self.assertEqual(CommunityBridgeDelivery.objects.count(), 0)
        self.assertEqual(CommunityBridgeReceipt.objects.count(), 0)

    def test_active_lease_checkpoint_and_cooldown_remain_byte_for_byte(self):
        self.repair(apply=True, thread_ts=[self.root])
        now = timezone.now()
        BridgeSyncJob.objects.update(checkpoint={"cursor": "retained-cursor"},
            due_at=now+timedelta(hours=1), backoff_seconds=3600, last_error_code="ratelimited",
            lease_token=uuid.uuid4(), lease_expires_at=now+timedelta(minutes=2))
        before = list(BridgeSyncJob.objects.order_by("pk").values())
        self.repair(apply=True, thread_ts=[self.root])
        self.assertEqual(list(BridgeSyncJob.objects.order_by("pk").values()), before)

    def test_only_completed_idle_thread_gets_next_pass_without_erasing_receipt(self):
        self.repair(apply=True, thread_ts=[self.root])
        now = timezone.now()
        BridgeSyncJob.objects.update(completed_at=now, due_at=now+timedelta(hours=1))
        archived = BridgeSyncJob.objects.get(state=self.state, kind="archive").due_at
        report = self.repair(apply=True, thread_ts=[self.root])
        job = BridgeSyncJob.objects.get(state=self.state, kind="thread")
        self.assertLessEqual(job.due_at, timezone.now())
        self.assertEqual(job.completed_at, now)
        self.assertEqual(BridgeSyncJob.objects.get(state=self.state, kind="archive").due_at, archived)
        self.assertEqual(report["jobs"][-1]["action"], "scheduled_next_pass")

    def test_pauses_restrictions_and_identity_changes_cannot_be_overridden(self):
        before = list(BridgeSyncJob.objects.order_by("pk").values())
        with override_settings(MESSAGE_SYNC_ENABLED=False), self.assertRaisesMessage(CommandError, "processing pause"):
            self.repair(apply=True)
        for field, value in (("enabled", False), ("hold_reason", "admin"), ("slack_archived", True),
                             ("slack_visibility", "private"), ("mirror_decision", "exclude")):
            old = getattr(self.channel, field)
            setattr(self.channel, field, value)
            self.channel.save()
            with self.subTest(field=field), self.assertRaises(CommandError):
                self.repair(apply=True)
            setattr(self.channel, field, old)
            self.channel.save()
        self.state.status = "paused"
        self.state.save()
        with self.assertRaisesMessage(CommandError, "paused or revoked"):
            self.repair(apply=True)
        self.assertEqual(list(BridgeSyncJob.objects.order_by("pk").values()), before)

    def test_invalid_or_cross_workspace_selection_is_rejected(self):
        for options in ({"workspace_id": "TOTHER"}, {"channel_id": "GPRIVATE"},
                        {"thread_ts": ["1.2"]}, {"thread_ts": [self.root]*21}):
            with self.subTest(options=options), self.assertRaises(CommandError):
                self.repair(apply=True, **options)
        self.assertEqual(self.calls, [])

    def test_scheduled_thread_runs_only_through_normal_member_page(self):
        self.repair(apply=True, thread_ts=[self.root])
        self.run_page("thread", source=self.root)
        self.assertIn("conversations_replies", [method for _, method, _ in self.calls])
        self.bot.assert_not_called()

    def test_file_caption_requires_same_verified_public_community_mapping(self):
        event = {"type": "message", "channel": "CROOM", "channel_type": "channel",
                 "ts": self.root, "user": "UAUTHOR", "subtype": "file_share",
                 "text": "Review the draft", "files": [{"id": "FREPORT"}]}
        for ix, (team, changes) in enumerate((
            ("TOTHER", {}), ("TTEST", {"slack_seen_at": None}), ("TTEST", {"audience": "members"}),
            ("TTEST", {"slack_archived": True}), ("TTEST", {"slack_visibility": "private"}),
        )):
            with self.subTest(changes=changes):
                type(self.channel).objects.filter(pk=self.channel.pk).update(
                    **{"slack_seen_at": timezone.now(), "audience": "community", "slack_archived": False,
                       "slack_visibility": "public", **changes})
                ingest_slack_event({"team_id": team, "event_id": f"denied:{ix}", "event": event})
                self.assertFalse(CommunityBridgeDelivery.objects.filter(channel=self.channel).exists())

    def test_captioned_file_parent_recovers_once_and_wakes_parked_replies(self):
        parent = {
            "ts": self.root, "user": "UAUTHOR", "subtype": "file_share", "text": "Review the draft",
            "files": [{"id": "FREPORT", "mimetype": "application/pdf", "title": "private-draft.pdf",
                       "url_private": "https://files.slack.com/private-draft.pdf"}],
        }
        replies = [
            {"ts": f"{self.now-30+i}.000001", "thread_ts": self.root, "user": "UREADER", "text": f"Reply {i}"}
            for i in range(8)
        ]
        # The old history scan consumed this identity before file captions were supported.
        identity = json.dumps(["TTEST", "CROOM", self.root], separators=(",", ":"))
        digest = hashlib.sha256(identity.encode()).hexdigest()
        ignored = CommunityBridgeReceipt.objects.create(
            channel=self.channel, platform="slack", receipt_key=f"sync:create:{digest}",
            source_channel_id="CROOM", source_message_id=self.root, event_type="file_share",
            status="ignored", error_text="unsupported_or_ignored_event:subtype:file_share",
        )
        original = CommunityBridgeReceipt.objects.values().get(pk=ignored.pk)

        def callback(message):
            return ingest_slack_event({
                "team_id": "TTEST", "event_id": f"callback:{message['ts']}",
                "event": {**message, "type": "message", "channel": "CROOM", "channel_type": "channel"},
            })

        for reply in replies:
            delivery = callback(reply)
            mark_delivery_waiting_for_parent(delivery_id=delivery["delivery_id"], parent_message_id=self.root)
        children = CommunityBridgeDelivery.objects.filter(channel=self.channel, source_parent_message_id=self.root)
        self.assertEqual(children.filter(status="waiting_parent").count(), len(replies))

        def provider(authority, conn, method, **kwargs):
            self.assertIn(method, {"conversations_info", "conversations_replies"})
            response = self.transport(authority, conn, method, **kwargs)
            if method == "conversations_replies":
                self.assertEqual(kwargs["ts"], self.root)
                response["messages"] = [parent, *replies]
            return response

        self.repair(apply=True, thread_ts=[self.root])
        with patch("integrations.services.slack_dm_mirror._invoke_slack_with_locked_connection", side_effect=provider):
            self.run_page("thread", source=self.root)
        self.bot.assert_not_called()
        root = CommunityBridgeDelivery.objects.get(channel=self.channel, source_message_id=self.root)
        self.assertEqual(root.receipt.receipt_key, f"sync:file-caption:v1:{digest}")
        self.assertEqual(root.payload["text"], parent["text"])
        self.assertEqual(root.payload["attachments"], [])
        self.assertNotIn("private-draft.pdf", json.dumps(root.payload))
        self.assertEqual(children.filter(status="waiting_parent").count(), len(replies))

        complete_create_delivery(delivery_id=root.pk, destination_message_id="a" * 64,
                                 destination_channel_id=self.channel.destination_channel_id)
        self.assertEqual(children.filter(status="pending").count(), len(replies))
        self.assertEqual(callback(parent)["reason"], "duplicate_source_message")
        self.assertEqual(self.channel.message_links.get(source_message_id=self.root).destination_message_id, "a" * 64)
        self.assertEqual(CommunityBridgeDelivery.objects.filter(channel=self.channel).count(), 1 + len(replies))
        self.assertEqual(CommunityBridgeReceipt.objects.values().get(pk=ignored.pk), original)

    def test_caption_removal_requires_live_original_same_author_and_destination(self):
        message = {"type": "message", "channel": "CROOM", "channel_type": "channel",
                   "ts": self.root, "user": "UAUTHOR", "subtype": "file_share",
                   "text": "Original caption", "files": [{"id": "FREPORT"}]}

        def send(key, event):
            return ingest_slack_event({"team_id": "TTEST", "event_id": key, "event": event})

        def change(key, **fields):
            return send(key, {"type": "message", "subtype": "message_changed", "channel": "CROOM",
                              "channel_type": "channel", "event_ts": f"{self.now-5}.000001",
                              "message": {**message, "text": "", **fields}})

        send("blank-create", {**message, "text": ""})
        change("absent")
        change("absent-nonempty", text="Unlinked edit")
        self.assertFalse(CommunityBridgeDelivery.objects.exists())
        root = send("create", message)
        change("another-author", user="UOTHER")
        change("shared", is_ext_shared=True)
        self.assertEqual(CommunityBridgeDelivery.objects.count(), 1)
        change("removed")
        change("removed")
        edit = CommunityBridgeDelivery.objects.get(delivery_type="edit")
        self.assertEqual(edit.source_message_id, self.root)
        self.assertEqual(edit.payload["text"], "File caption removed.")
        self.assertNotIn(message["text"], json.dumps(edit.payload))
        complete_create_delivery(delivery_id=root["delivery_id"], destination_message_id="a" * 64,
                                 destination_channel_id=self.channel.destination_channel_id)
        self.channel.message_links.update(destination_deleted_at=timezone.now())
        change("deleted")
        change("deleted-nonempty", text="Invalid restoration")
        self.assertEqual(CommunityBridgeDelivery.objects.count(), 2)

    def test_history_repairs_missing_caption_removal_once_without_unlinked_placeholders(self):
        message = {"type": "message", "channel": "CROOM", "channel_type": "channel",
                   "ts": self.root, "user": "UAUTHOR", "subtype": "file_share",
                   "text": "Original caption", "files": [{"id": "FREPORT"}]}
        created = ingest_slack_event({"team_id": "TTEST", "event_id": "parent", "event": message})
        complete_create_delivery(delivery_id=created["delivery_id"], destination_message_id="b" * 64,
                                 destination_channel_id=self.channel.destination_channel_id)
        emptied = {**message, "text": "", "edited": {"ts": f"{self.now-4}.000001"}}
        blank = {**emptied, "ts": f"{self.now-10}.000001"}

        def provider(authority, conn, method, **kwargs):
            response = self.transport(authority, conn, method, **kwargs)
            if method in {"conversations_history", "conversations_replies"}:
                response["messages"] = [emptied, blank]
            return response

        with patch("integrations.services.slack_dm_mirror._invoke_slack_with_locked_connection", side_effect=provider):
            self.run_page("archive")
            self.run_page("thread", source=self.root)
        self.assertEqual(CommunityBridgeDelivery.objects.count(), 2)
        edit = CommunityBridgeDelivery.objects.get(delivery_type="edit")
        self.assertTrue(edit.source_event_key.startswith("sync:content:"))
        self.assertEqual(edit.source_message_id, self.root)
        self.assertEqual(edit.source_revision, emptied["edited"]["ts"])
        self.assertEqual(edit.payload["text"], "File caption removed.")
        self.assertEqual(self.channel.message_links.get().destination_message_id, "b" * 64)
        self.bot.assert_not_called()

    def test_reader_loss_keeps_scheduled_work_and_never_uses_bot(self):
        self.repair(apply=True, thread_ts=[self.root])
        type(self.a).objects.update(status="paused")
        self.run_page("thread", source=self.root)
        self.assertEqual(self.calls, [])
        self.assertTrue(BridgeSyncJob.objects.filter(state=self.state, kind="thread", source_object_key=self.root).exists())
        self.assertEqual(CommunityBridgeDelivery.objects.count(), 0)
        self.bot.assert_not_called()

    def test_retired_commands_cannot_directly_replay_history(self):
        names = ["backfill_community_bridge_thread_references", "repair_community_bridge_slack_thread",
                 "reconcile_community_bridge_slack_threads", "repair_community_bridge_threads",
                 "backfill_community_bridge_slack_avatars", "backfill_community_bridge_slack_mentions"]
        for name in names:
            with self.subTest(command=name), self.assertRaisesMessage(CommandError, "Unknown command"):
                call_command(name, apply=True, stdout=StringIO())
        self.assertEqual(self.calls, [])
        self.bot.assert_not_called()
