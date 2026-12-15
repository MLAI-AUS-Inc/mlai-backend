"""Validate external operators' signed readbacks for the existing deletion ledger."""

import base64
import hashlib
import json
import logging

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import deletion_tasks
from .models import AccountDeletionRequest, AccountDeletionTask

logger = logging.getLogger(__name__)

BACKUPS = "backups_and_processor_copies"
CHECKS = {
    "relay_messages_and_media": {"messages", "media", "search_indexes", "caches"},
    "bridge_copies_and_credentials": {"managed_copies", "queued_copies", "credentials", "mapping_payloads"},
    BACKUPS: {"backups", "processor_copies", "restore_exclusions"},
}


class ReceiptError(ValueError):
    """No verified completion can be recorded for this case."""


def verify(raw, *, request, task, since, now):
    """Verify exact signed bytes, case, scope, task, policy and zero-residue checks."""
    keys = settings.COMMUNITY_CHAT_DELETION_RECEIPT_KEYS
    target = task.target
    if target not in CHECKS or not isinstance(keys, dict) or not keys.get(target):
        raise ReceiptError("No trusted external verifier for this target.")
    try:
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
            raise ReceiptError("Invalid receipt envelope.")
        payload = base64.b64decode(envelope["payload"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        public_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(keys[target], validate=True))
        public_key.verify(signature, payload)
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ReceiptError("Invalid payload.")
        checked_at = parse_datetime(data["checked_at"])
    except (ValueError, TypeError, KeyError, InvalidSignature, OverflowError, RecursionError):
        raise ReceiptError("Invalid receipt, verifier key, timestamp or signature.") from None
    expected = {
        "protocol": "mlai-deletion-v1", "request": str(request.pk), "task": str(task.pk),
        "policy": request.policy_version, "target": target, "scope": request.scope,
    }
    if (set(data) != set(expected) | {"checked_at", "remaining"}
            or any(data[key] != value for key, value in expected.items())):
        raise ReceiptError("Receipt does not match this task and policy.")
    if not checked_at or timezone.is_naive(checked_at) or not since <= checked_at <= now:
        raise ReceiptError("Readback must follow verified prerequisites and cannot be in the future.")
    counts = data["remaining"]
    if (not isinstance(counts, dict) or set(counts) != CHECKS[target]
            or any(type(n) is not int or n != 0 for n in counts.values())):
        raise ReceiptError("Every required readback must show zero remaining.")
    return {"verified_targets": len(counts), "remaining_rows": 0}, hashlib.sha256(payload).hexdigest()


@transaction.atomic
def verify_case(request_id, target, raw, *, apply=False):
    """Preview by default. Only trusted external services attest to external cleanup."""
    if target not in CHECKS or len(raw) > 8192:
        raise ReceiptError("Unknown external target or oversized receipt.")
    request = AccountDeletionRequest.objects.select_for_update().get(pk=request_id)
    task = request.tasks.select_for_update().get(target=target)
    if request.status == AccountDeletionRequest.Status.COMPLETED or task.status == AccountDeletionTask.Status.COMPLETED:
        raise ReceiptError("This case or target is already closed.")
    required = [name for name in deletion_tasks.CHAT_TARGETS if name != BACKUPS] if target == BACKUPS else ["chat_access"]
    if not deletion_tasks.targets_verified(request, required):
        raise ReceiptError("Prerequisite erasure is unverified.")
    completed = list(request.tasks.filter(target__in=required).values_list("completed_at", flat=True))
    if len(completed) != len(required) or not all(completed):
        raise ReceiptError("Prerequisite time is missing.")
    counts, digest = verify(raw, request=request, task=task, since=max(request.requested_at, *completed), now=timezone.now())
    if not apply:
        return digest
    if not settings.COMMUNITY_CHAT_ACCOUNT_DELETION_WORKER_ENABLED:
        raise ReceiptError("Deletion processing is paused.")
    claim = deletion_tasks.claim_task(task.pk)
    if not claim or not deletion_tasks.complete_task(task.pk, attempt=claim.attempts, verified_counts=counts):
        raise ReceiptError("The task cannot currently be completed.")
    transaction.on_commit(lambda: logger.info("deletion_receipt_verified target=%s sha256=%s", target, digest))
    return digest
