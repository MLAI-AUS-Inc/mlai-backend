"""First-party Points Admin review and publish admission for native event recaps."""

import hashlib
import re
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from community_chat.volunteer.access import community_id, flag
from community_chat.volunteer.models import VolunteerRecognition, VolunteerSourceReceipt
from core.models import User

ACTION = "boost_event_recap"
RECEIPT_KIND = "boost_recap_publication"
PREFIX = "Event recap:"
REWARD_MICROROO = 6_000_000
REVIEW_WINDOW = timedelta(days=7)
POLICY = {
    "key": ACTION,
    "version": "native-boost-recap-v1",
    "title": "Review an MLAI event recap for #boost-my-socials",
    "description": (
        "Approve only a first-person recap of an MLAI-hosted event from the past 60 days "
        "with a link to the member's own recap. Check the event and link before approving. "
        "The member can send the reviewed text once and earns 6 Roo after it is published."
    ),
    # Approval grants permission. The wallet reward follows the stored-event receipt.
    "reward_roo": "0",
    "reward_max_roo": "0",
    "requires_attendance": False,
    "period": "post",
    "cap_group": ACTION,
}


def recap_is_enabled():
    """The Points Admin review queue must be available before taking requests."""
    return settings.COMMUNITY_CHAT_BOOST_RECAPS_ENABLED and flag("enabled")


def valid_recap(text):
    """Check the explicit review request without fetching or sending its content."""
    if not isinstance(text, str) or len(text) > 4000 or not text.startswith(PREFIX):
        return False
    for match in re.finditer(r"https://[^\s<>]+", text[len(PREFIX):]):
        try:
            url = urlsplit(match.group())
            if url.hostname and "." in url.hostname and not url.username and not url.password:
                return True
        except ValueError:
            continue
    return False


def _receipts():
    return VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin="native_boost", kind=RECEIPT_KIND,
    )


def _key(event_id):
    return f"native-boost-recap:{event_id}"


def live_native_recap(event_id):
    """Return the authoritative free admission, including in-flight publication."""
    return _receipts().filter(source_key=_key(event_id), status__in=("recorded", "processed")).first()


def recap_decision(*, user, event_id, channel_id, text, dry_run):
    """Called under the wallet's member lock for non-dry-run requests."""
    from .native_boost import NativeBoostConflictError

    existing = _receipts().filter(source_key=_key(event_id)).first()
    if existing is not None:
        if existing.actor_id != user.pk:
            raise NativeBoostConflictError("event_id is already bound to another member")
        return "refunded" if existing.status == "voided" else "recap_approved"
    if not recap_is_enabled():
        return "recap_unavailable"
    if not valid_recap(text):
        return "recap_invalid"

    digest = hashlib.sha256(text.encode()).hexdigest()
    # Use a recent approved decision for this exact text only. Existing requests
    # remain in the member's contribution history after they expire.
    request_key = f"native-boost-recap:v1:{channel_id}:{digest}"
    recognitions = VolunteerRecognition.objects.filter(
        community=community_id(), user=user, action_key=ACTION, outcome_key=request_key,
    )
    request = recognitions.first()
    if request is None:
        if not dry_run:
            recognitions.create(
                community=community_id(), user=user, action_key=ACTION, outcome_key=request_key,
                policy_snapshot=POLICY, occurred_at=timezone.now(), evidence=text,
            )
        return "recap_pending"
    if request.status in ("pending", "needs_update"):
        return "recap_pending"
    if request.status != "approved" or request.updated_at < timezone.now() - REVIEW_WINDOW:
        return "recap_declined"
    if _receipts().filter(recognition=request, status__in=("recorded", "processed")).exists():
        return "recap_used"
    if not dry_run:
        _receipts().create(
            source_key=_key(event_id), community=community_id(), actor=user,
            origin="native_boost", kind=RECEIPT_KIND, recognition=request,
            source={"channel_id": channel_id, "source_id": event_id},
            occurred_at=timezone.now(), status="recorded",
        )
    return "recap_approved"


def void_recap(event_id, owner_ids):
    """Release a reserved recap when the relay confirms the post was not stored."""
    from .native_boost import NativeBoostConflictError

    receipt = _receipts().filter(source_key=_key(event_id)).first()
    if receipt is None:
        return None
    if receipt.actor_id not in owner_ids:
        raise NativeBoostConflictError("event_id is already bound to another member")
    if receipt.status == "processed":
        raise NativeBoostConflictError("recap has already been published")
    if receipt.status == "voided":
        return "already_refunded"
    receipt.status = "voided"
    receipt.save(update_fields=("status", "updated_at"))
    return "refunded"


@transaction.atomic
def confirm_recap_publication(*, event_id, channel_id, public_key, content):
    """Reward a reviewed recap once when its authenticated relay callback arrives."""
    from .native_boost import HEX64, _verified_user
    from .services import PointsService
    from community_chat.volunteer.services import after_contribution

    if (channel_id != settings.COMMUNITY_CHAT_BOOST_CHANNEL_ID
            or not isinstance(event_id, str) or not HEX64.fullmatch(event_id)
            or not isinstance(public_key, str) or not HEX64.fullmatch(public_key)):
        return
    candidate = live_native_recap(event_id)
    if candidate is None or candidate.status == "processed":
        return
    user = User.objects.select_for_update().get(pk=candidate.actor_id)
    receipt = live_native_recap(event_id)
    if receipt is None or receipt.status == "processed":
        return
    request = VolunteerRecognition.objects.select_for_update().filter(
        pk=receipt.recognition_id, user=user, action_key=ACTION, status="approved",
    ).first()
    if request is None or request.evidence != content or _verified_user(public_key) != user:
        return
    request.ledger, created = PointsService.credit_volunteer(
        user, REWARD_MICROROO, idempotency_key=_key(event_id),
        reference_id=str(request.pk), description="MLAI event recap",
        actor_id="MLAI_CHAT",
    )
    request.reward_microroo = REWARD_MICROROO
    request.save(update_fields=("ledger", "reward_microroo", "updated_at"))
    receipt.status = "processed"
    receipt.save(update_fields=("status", "updated_at"))
    if created:
        after_contribution(user, request)
