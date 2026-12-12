"""Check committed Chat boosts and retain evidence for moderation and alerts."""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from integrations.models import CommunityBridgeChannel, CommunityBridgeDelivery, CommunityBridgeMessageLink

from .models import BoostModerationWork, BoostPostAdmission, Ledger
from .native_boost import (
    NativeBoostPostAdmissionService, _verified_user, native_boost_route, native_charge_key, native_refund_key,
)
from .native_boost_recaps import live_native_recap

KINDS = frozenset({9, 40002, 40006, 45001})
ROOM = "1d9af6d1-0b19-5bc1-9246-c85110cf5c8d"
WORKSPACE = "T05N9C1QSJC"
SLACK_ROOM = "C09BQAWJ66R"


def active_mapping(channel):
    return CommunityBridgeChannel.objects.filter(
        enabled=True, slack_workspace_id=WORKSPACE, slack_channel_id=SLACK_ROOM,
        destination_platform="buzz", destination_channel_id=channel,
        slack_visibility="public", audience="community",
    ).first()


def native_work(event_id):
    return BoostModerationWork.objects.filter(key=f"native:{ROOM}:{event_id}", kind="native")


def record_attempt(event_id, public_key):
    native_work(event_id).get_or_create(
        key=f"native:{ROOM}:{event_id}",
        defaults={
            "kind": "native", "state": "awaiting_event", "data": {"author": public_key},
            "due_at": timezone.now() + timedelta(minutes=5),
        },
    )


def record_alert(source, reference, reason, *, resolution=None):
    BoostModerationWork.objects.get_or_create(
        key=f"alert:{ROOM}:{source}:{reference}:{reason}",
        defaults={
            "kind": "alert", "state": "pending",
            "data": {"source": source, "reference": reference, "reason": reason, "resolution": resolution},
        },
    )


def resolve_alert(source, reference, reason, resolution):
    work = BoostModerationWork.objects.select_for_update().filter(
        key=f"alert:{ROOM}:{source}:{reference}:{reason}", kind="alert",
    ).first()
    if work is None or work.data.get("resolution") == resolution:
        return
    work.data = {**work.data, "resolution": resolution}
    if work.state == "delivered":
        work.state = "pending"
        work.due_at = timezone.now()
    work.save(update_fields=["state", "data", "due_at", "updated_at"])


def _native_decision(event_id, public_key, mapping, *, recap):
    user = _verified_user(public_key)
    if user is None:
        return "identity_unverified", None

    charge = Ledger.objects.filter(idempotency_key=native_charge_key(event_id)).first()
    review = live_native_recap(event_id)
    refund = Ledger.objects.filter(idempotency_key=native_refund_key(event_id)).exists()
    if refund:
        return "refund_conflict", None
    if charge and (
        charge.user_id != user.pk or charge.kind != "SPEND" or charge.source != "TOOLS"
        or charge.delta >= 0 or charge.service_refunds.exists()
    ):
        return "ledger_conflict", None
    if review and (review.actor_id != user.pk or charge):
        return "review_conflict", None

    links = CommunityBridgeMessageLink.objects.filter(
        channel=mapping, source_platform="buzz", source_channel_id=mapping.destination_channel_id,
        source_message_id=event_id, destination_platform="slack",
        destination_channel_id=mapping.slack_channel_id, source_parent_message_id="",
        destination_parent_message_id="",
    )
    link = links.first()
    if link and link.source_author_id != public_key:
        return "mirror_conflict", None
    slack = BoostPostAdmission.objects.filter(
        workspace_id=mapping.slack_workspace_id, channel_id=mapping.slack_channel_id,
        root_message_ts=link.destination_message_id, status="approved",
    ).first() if link else None
    if slack and slack.user_id != user.pk:
        return "mirror_conflict", None
    if slack and slack.ledger_entry_id and (charge or review):
        if not charge or slack.ledger_entry_id != charge.pk:
            return "duplicate_debit", None
    if review:
        return "recap", str(review.pk)
    if charge:
        return "paid", charge.pk
    if slack and slack.ledger_entry_id:
        ledger = slack.ledger_entry
        if ledger.kind == "SPEND" and ledger.delta < 0 and not ledger.service_refunds.exists():
            return "paid", ledger.pk
        return "ledger_conflict", None
    if recap:
        return "review_missing", None

    # The caller holds the exact event's work lock. The existing admission
    # service applies the wallet lock and the same idempotency key as ingest.
    decision = NativeBoostPostAdmissionService.admit(
        event_id=event_id, public_key=public_key, channel_id=mapping.destination_channel_id,
    )
    if decision.status == "approved":
        return "recovered_paid", decision.ledger_entry_id
    if decision.status == "insufficient_points":
        return "removal_pending", None
    return "admission_unresolved", None


@transaction.atomic
def verify_publication(*, event_id, public_key, channel, sequence, epoch, recap, deleted, first_seen, agent):
    """Persist the decision before a verification cursor may advance."""
    mapping = active_mapping(channel)
    if mapping is None:
        return "mapping_unavailable"
    work, created = native_work(event_id).select_for_update().get_or_create(
        key=f"native:{ROOM}:{event_id}",
        defaults={"kind": "native", "state": "new", "data": {"author": public_key}},
    )
    if work.data.get("author") != public_key:
        record_alert("chat", event_id, "identity_conflict")
        return "identity_conflict"
    if deleted:
        if created or work.state in {"new", "awaiting_event", "removal_pending"}:
            work.state = "slack_removal_pending" if work.state == "removal_pending" else "removed"
            work.data = {**work.data, "epoch": epoch, "sequence": sequence, "chat_removed": True}
            work.save(update_fields=["state", "data", "updated_at"])
        return work.state
    if work.state not in {"new", "awaiting_event"}:
        return work.state

    # Do not perform a belated points charge without reconstructing pricing at
    # publication time. Existing paid or recap decisions can still be verified.
    if agent:
        state, decision_id = "agent_bypass", None
    else:
        state, decision_id = _native_decision(event_id, public_key, mapping, recap=recap or not first_seen)
    if not first_seen and state == "review_missing" and not recap:
        state = "pricing_unverified"
    work.state = state
    work.data = {**work.data, "epoch": epoch, "sequence": sequence, "decision_id": decision_id}
    work.save(update_fields=["state", "data", "updated_at"])
    resolve_alert("chat", event_id, "publication_unconfirmed", "publication confirmed")
    if state == "recovered_paid":
        record_alert("chat", event_id, "missing_admission", resolution="paid")
    elif state not in {"paid", "recap"}:
        record_alert("chat", event_id, state)
    return state


def moderation_enabled():
    return settings.COMMUNITY_CHAT_BOOST_VERIFICATION_ENABLED


def mirror_create_decision(delivery):
    cutoff = settings.COMMUNITY_CHAT_BOOST_VERIFY_FROM
    if (
        not moderation_enabled() or cutoff <= 0
        or delivery.get("source_platform") != "buzz" or delivery.get("target_platform") != "slack"
        or delivery.get("delivery_type") != "create" or delivery.get("source_parent_message_id")
        or delivery.get("source_channel_id") != ROOM or delivery.get("target_channel_id") != SLACK_ROOM
        or int(delivery["created_at"]) < cutoff
    ):
        return "allow"
    event_id = delivery["source_message_id"]
    state = native_work(event_id).values_list("state", flat=True).first()
    if state in {"removed", "removal_pending", "slack_removal_pending", "refund_conflict", "refunded"}:
        return "cancel"
    if native_boost_route(event_id) or state in {"paid", "recap", "recovered_paid"}:
        return "allow"
    return "wait"


def _slack_copies(mapping, event_id):
    return CommunityBridgeMessageLink.objects.filter(
        channel=mapping, source_platform="buzz", source_channel_id=ROOM, source_message_id=event_id,
        source_parent_message_id="", destination_platform="slack", destination_channel_id=SLACK_ROOM,
        destination_parent_message_id="",
    )


@transaction.atomic
def pending_slack_removals():
    mapping = active_mapping(ROOM)
    if mapping is None:
        return []
    jobs = []
    pending = BoostModerationWork.objects.select_for_update(skip_locked=True).filter(
        kind="native", state="slack_removal_pending", due_at__lte=timezone.now(),
    ).order_by("due_at")[:10]
    for work in pending:
        event_id = work.key.rsplit(":", 1)[-1]
        links = _slack_copies(mapping, event_id)
        link = links.filter(source_author_id=work.data.get("author")).first()
        if link:
            jobs.append({"event_id": event_id, "ts": link.destination_message_id})
        elif not links.exists() and not CommunityBridgeDelivery.objects.filter(
            channel=mapping, source_platform="buzz", target_platform="slack",
            source_channel_id=ROOM, source_message_id=event_id,
            delivery_type="create",
        ).exclude(last_error__in=("boost_rejected_before_mirror",)).exclude(
            last_error__startswith="PublicBridgeConsentRequired:",
        ).exists():
            # New creates for this source are fenced by mirror_create_decision.
            work.state = "removed"
            work.data = {**work.data, "slack_absent": True}
            resolve_alert("chat", event_id, "removal_pending", "Chat removed and Slack copy absent")
        else:
            record_alert("chat", event_id, "slack_removal_unverified")
        work.due_at = timezone.now() + timedelta(seconds=30)
        work.save(update_fields=["state", "data", "due_at", "updated_at"])
    return jobs


@transaction.atomic
def confirm_slack_removal(event_id, timestamp):
    work = native_work(event_id).select_for_update().filter(state="slack_removal_pending").first()
    if work is None:
        return native_work(event_id).filter(state="removed", data__slack_removed_ts=timestamp).exists()
    mapping = active_mapping(ROOM)
    if mapping is None or not _slack_copies(mapping, event_id).filter(
        destination_message_id=timestamp, source_author_id=work.data.get("author"),
    ).exists():
        return False
    work.state = "removed"
    work.data = {**work.data, "slack_removed_ts": timestamp}
    work.save(update_fields=["state", "data", "updated_at"])
    resolve_alert("chat", event_id, "removal_pending", "removed from Chat and Slack")
    resolve_alert("chat", event_id, "slack_removal_unverified", "Slack removal verified")
    return True
