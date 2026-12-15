"""Synthetic signatures and timestamps only."""
import base64
from datetime import timedelta
import json
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.test import SimpleTestCase
from django.utils import timezone

from community_chat import deletion_receipts as receipts


def b64(value):
    return base64.b64encode(value).decode("ascii")


class ReceiptTests(SimpleTestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.now = timezone.now()
        self.since = self.now - timedelta(minutes=5)
        self.request = Obj(pk="case", scope="chat_data", policy_version="1")
        self.task = Obj(pk="work", target="relay_messages_and_media", status="pending")
        self.keys = {name: b64(self.key.public_key().public_bytes_raw()) for name in receipts.CHECKS}

    def envelope(self, **overrides):
        data = {
            "protocol": "mlai-deletion-v1", "request": "case", "task": "work", "target": self.task.target,
            "scope": "chat_data", "policy": "1", "checked_at": self.now.isoformat(),
            "remaining": dict.fromkeys(receipts.CHECKS[self.task.target], 0), **overrides,
        }
        payload = json.dumps(data).encode()
        return json.dumps({"payload": b64(payload), "signature": b64(self.key.sign(payload))}).encode()

    def check(self, raw):
        with self.settings(COMMUNITY_CHAT_DELETION_RECEIPT_KEYS=self.keys):
            return receipts.verify(raw, request=self.request, task=self.task, since=self.since, now=self.now)

    def test_signed_zero_readbacks_only_for_external_tasks(self):
        for target, fields in receipts.CHECKS.items():
            self.task.target = target
            counts, digest = self.check(self.envelope())
            self.assertEqual(counts, {"remaining_rows": 0, "verified_targets": len(fields)})
            self.assertEqual(len(digest), 64)
        self.task.target = "chat_access"
        with self.assertRaises(receipts.ReceiptError):
            self.check(b"{}")

    def test_rejects_mismatches_missing_fields_false_zero_bad_time_and_residue(self):
        clean = dict.fromkeys(receipts.CHECKS[self.task.target], 0)
        for changes in ({"scope": "shared_mlai_account"}, {"request": "other"}, {"policy": "old"},
                        {"task": "other"}, {"target": receipts.BACKUPS}, {"remaining": {}},
                        {"remaining": {**clean, "media": False}}, {"remaining": {**clean, "messages": 1}},
                        {"checked_at": (self.since - timedelta(seconds=1)).isoformat()},
                        {"checked_at": (self.now + timedelta(seconds=1)).isoformat()},
                        {"checked_at": "2020-01-01"}, {"email": "unexpected"}):
            with self.subTest(fields=list(changes)), self.assertRaises(receipts.ReceiptError):
                self.check(self.envelope(**changes))

    def test_tampering_unknown_key_and_untrusted_signature(self):
        raw = self.envelope()
        body = json.loads(raw)
        body["payload"] = b64(base64.b64decode(body["payload"]) + b" ")
        with self.assertRaises(receipts.ReceiptError):
            self.check(json.dumps(body))
        self.key = Ed25519PrivateKey.generate()
        with self.assertRaises(receipts.ReceiptError):
            self.check(self.envelope())
        self.keys = {}
        with self.assertRaises(receipts.ReceiptError):
            self.check(raw)

    def test_preview_does_not_claim_and_failed_prerequisites_never_complete(self):
        record = MagicMock(pk="case", scope="chat_data", policy_version="1",
                           requested_at=self.since, status="processing")
        self.task.status = "pending"
        record.tasks.select_for_update.return_value.get.return_value = self.task
        record.tasks.filter.return_value.values_list.return_value = [self.since]
        with self.settings(COMMUNITY_CHAT_DELETION_RECEIPT_KEYS=self.keys), \
             patch.object(receipts.AccountDeletionRequest, "objects") as records, \
             patch.object(receipts.deletion_tasks, "targets_verified", return_value=True) as ready, \
             patch.object(receipts.deletion_tasks, "claim_task") as claim:
            records.select_for_update.return_value.get.return_value = record
            verify = receipts.verify_case.__wrapped__  # no database or transaction in this unit test
            verify("case", self.task.target, self.envelope())
            ready.return_value = False
            with self.assertRaises(receipts.ReceiptError):
                verify("case", self.task.target, self.envelope(), apply=True)
            claim.assert_not_called()

    def test_application_requires_a_live_worker_and_uses_the_existing_lease(self):
        record = MagicMock(pk="case", scope="chat_data", policy_version="1",
                           requested_at=self.since, status="processing")
        self.task.status = "pending"
        record.tasks.select_for_update.return_value.get.return_value = self.task
        record.tasks.filter.return_value.values_list.return_value = [self.since]
        with self.settings(COMMUNITY_CHAT_DELETION_RECEIPT_KEYS=self.keys), \
             patch.object(receipts.AccountDeletionRequest, "objects") as records, \
             patch.object(receipts.deletion_tasks, "targets_verified", return_value=True), \
             patch.object(receipts.deletion_tasks, "claim_task") as claim, \
             patch.object(receipts.deletion_tasks, "complete_task") as complete, \
             patch.object(receipts.transaction, "on_commit") as on_commit:
            records.select_for_update.return_value.get.return_value = record
            verify = receipts.verify_case.__wrapped__
            args = ("case", self.task.target, self.envelope())
            with self.settings(COMMUNITY_CHAT_ACCOUNT_DELETION_WORKER_ENABLED=False):
                with self.assertRaises(receipts.ReceiptError):
                    verify(*args, apply=True)
                claim.assert_not_called()
            with self.settings(COMMUNITY_CHAT_ACCOUNT_DELETION_WORKER_ENABLED=True):
                claim.return_value = None
                with self.assertRaises(receipts.ReceiptError):
                    verify(*args, apply=True)
                complete.assert_not_called()
                claim.return_value = Obj(attempts=3)
                complete.return_value = True
                verify(*args, apply=True)
                complete.assert_called_once_with("work", attempt=3,
                    verified_counts={"verified_targets": 4, "remaining_rows": 0})
                on_commit.assert_called_once()

    def test_backup_readback_waits_for_all_other_chat_targets(self):
        self.task.target = receipts.BACKUPS
        record = MagicMock(status="processing")
        record.tasks.select_for_update.return_value.get.return_value = self.task
        with patch.object(receipts.AccountDeletionRequest, "objects") as records, \
             patch.object(receipts.deletion_tasks, "targets_verified", return_value=False) as ready:
            records.select_for_update.return_value.get.return_value = record
            with self.assertRaises(receipts.ReceiptError):
                receipts.verify_case.__wrapped__("case", self.task.target, self.envelope())
            self.assertEqual(set(ready.call_args.args[1]), set(receipts.deletion_tasks.CHAT_TARGETS) - {receipts.BACKUPS})
