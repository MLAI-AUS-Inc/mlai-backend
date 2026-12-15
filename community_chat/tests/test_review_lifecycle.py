"""Exercise both deletion scopes end to end on disposable accounts only."""

import base64
import json
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.contrib.auth import authenticate, get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat import deletion_receipts, deletion_schedule, deletion_tasks, inbox_erasure
from community_chat.deletion_account import AccountErasureBlocked, finish_account
from community_chat.models import AccountDeletionRequest, AccountDeletionCompletionNotice, AiConsentRecord
from community_chat.tests.test_account_profiles import credentials_for
from community_chat.tests.test_deletion_notice import KEY_SETTINGS
from community_chat.tests.test_inbox_erasure import COMMUNITY
from roo.models import PointsAccount
from system_email import transport_resend


def _b64(data):
    return base64.b64encode(data).decode("ascii")


@override_settings(
    **KEY_SETTINGS,
    COMMUNITY_CHAT_SIGNUP_ENABLED=False,
    APPLE_IAP_ENABLED=True,
    COMMUNITY_CHAT_DELETION_TIMEFRAME="Within 30 days",
    COMMUNITY_CHAT_ALLOWED_ORIGINS=["mlaichat://callback"],
    COMMUNITY_CHAT_ACCOUNT_DELETION_NOTICE_ENABLED=True,
    COMMUNITY_CHAT_ACCOUNT_DELETION_WORKER_ENABLED=True,
    COMMUNITY_CHAT_INBOX_ERASURE_ENABLED=True,
    MLAI_CHAT_ACCOUNT_KEY_SECRET="synthetic-erasure-account-secret-32-bytes",
    SYSTEM_EMAIL_RESEND_API_KEY="test-only",
    MLAI_SYSTEM_FROM_EMAIL="privacy@example.test",
)
class ReviewDeletionLifecycleTests(TestCase):
    """Real Postgres ledger, scheduler and finaliser. No external I/O."""

    def setUp(self):
        self.address = "release-test@example.test"
        self.password = "disposable-test-only"
        self.user = get_user_model().objects.create_user(email=self.address, password=self.password)
        self.client = APIClient()
        token = credentials_for(self.user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.url = reverse("community_chat_account_deletion")
        self.keys = {name: Ed25519PrivateKey.generate() for name in deletion_receipts.CHECKS}
        self.cursors = {"cursor"}
        self.stores = {name: dict.fromkeys(keys, 1) for name, keys in deletion_receipts.CHECKS.items()}
        AiConsentRecord.objects.create(user=self.user, purpose="roo_chat", granted_at=timezone.now())

    def _adapter(self, method, path):
        if method == "GET" and path == "/v1/capabilities":
            return {"community_id": COMMUNITY, "member_account_protocols": [inbox_erasure.PROTOCOL]}, None
        self.assertEqual(method, "DELETE")
        self.assertTrue(path.startswith("/v2/inbox-accounts/"))
        self.cursors.clear()
        return {
            "community_id": COMMUNITY, "status": "erased", "account_key": path.split("/")[-1],
            "deleted_rows": 1, "remaining_rows": len(self.cursors),
        }, None

    def _receipt(self, record, target):
        work = record.tasks.get(target=target)
        payload = json.dumps({
            "protocol": "mlai-deletion-v1", "request": str(record.pk), "task": str(work.pk),
            "scope": record.scope, "policy": record.policy_version, "target": target,
            "checked_at": timezone.now().isoformat(), "remaining": self.stores[target],
        }).encode()
        signature = self.keys[target].sign(payload)
        return json.dumps({"payload": _b64(payload), "signature": _b64(signature)}).encode()

    def _exercise(self, scope):
        full = scope == AccountDeletionRequest.Scope.ACCOUNT
        # iOS fetches the store on every authenticated launch, even without a purchase.
        catalogue = self.client.get("/api/v1/community-chat/apple-iap/")
        self.assertEqual(catalogue.status_code, 200)
        self.assertEqual(catalogue.data["digital_balance_microroo"], 0)
        self.assertFalse(PointsAccount.objects.filter(user=self.user).exists())
        version = self.client.get(self.url).data["version"]
        body = {"scope": scope, "confirmed": True, "policy_version": version}
        first = self.client.post(self.url, body, format="json")
        self.assertEqual(first.status_code, 201)
        duplicate = self.client.post(self.url, body, format="json")
        self.assertEqual(first.data["request"]["id"], duplicate.data["request"]["id"])
        record = AccountDeletionRequest.objects.get(pk=first.data["request"]["id"])
        keys = {target: _b64(key.public_key().public_bytes_raw()) for target, key in self.keys.items()}
        with self.settings(COMMUNITY_CHAT_DELETION_RECEIPT_KEYS=keys), patch.object(
            inbox_erasure.adapter, "_request", side_effect=self._adapter,
        ), patch.object(transport_resend, "send", return_value="local-only") as send:
            deletion_schedule.scheduled_cleanup()
            self.assertEqual(self.cursors, set())
            self.assertTrue(deletion_tasks.targets_verified(
                record, ["chat_access", "chat_profile_and_preferences", "relay_inbox_cursors"],
            ))
            self.assertFalse(AiConsentRecord.objects.filter(user_id=self.user.pk).exists())
            self.assertIn(self.client.get(self.url).status_code, (401, 403))
            deletion_schedule.scheduled_notices()
            send.assert_not_called()
            if full:
                with self.assertRaises(AccountErasureBlocked):
                    finish_account(record.pk, apply=True)
            for target in ("relay_messages_and_media", "bridge_copies_and_credentials", deletion_receipts.BACKUPS):
                with self.assertRaises(deletion_receipts.ReceiptError):
                    deletion_receipts.verify_case(record.pk, target, self._receipt(record, target), apply=True)
                self.stores[target] = dict.fromkeys(self.stores[target], 0)
                raw = self._receipt(record, target)
                digest = deletion_receipts.verify_case(record.pk, target, raw)
                self.assertEqual(deletion_receipts.verify_case(record.pk, target, raw, apply=True), digest)
            if full:
                self.assertEqual(finish_account(record.pk)["status"], "ready_for_review")
                self.assertEqual(finish_account(record.pk, apply=True)["status"], "completed")
            record.refresh_from_db()
            self.assertEqual(record.status, record.Status.COMPLETED)
            self.assertEqual(record.user_id, None if full else self.user.pk)
            self.assertEqual(get_user_model().objects.filter(pk=self.user.pk).exists(), not full)
            self.assertEqual(authenticate(username=self.address, password=self.password) is None, full)
            deletion_schedule.scheduled_notices()
            deletion_schedule.scheduled_notices()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0]["to"], [self.address])
            notice = AccountDeletionCompletionNotice.objects.get(request=record)
            self.assertEqual(notice.status, notice.Status.ACCEPTED)
            self.assertEqual(notice.encrypted_recipient, "")

    def test_whole_account_loses_access_while_completion_waits_for_all_receipts(self):
        self._exercise(AccountDeletionRequest.Scope.ACCOUNT)

    def test_chat_only_revokes_sessions_but_preserves_the_shared_identity(self):
        self._exercise(AccountDeletionRequest.Scope.CHAT)
