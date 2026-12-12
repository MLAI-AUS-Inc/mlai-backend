"""Read-back for a rejected Slack boost's Chat mirror."""

from django.db.models import Q

from integrations.models import (
    CommunityBridgeChannel,
    CommunityBridgeDelivery,
    CommunityBridgeDeliveryStatus,
    CommunityBridgeMessageLink,
)
from integrations.services.community_bridge.buzz import BuzzBridgeClient, BuzzBridgeError

_IN_FLIGHT = (
    CommunityBridgeDeliveryStatus.PENDING,
    CommunityBridgeDeliveryStatus.WAITING_FOR_PARENT,
    CommunityBridgeDeliveryStatus.PROCESSING,
    CommunityBridgeDeliveryStatus.FAILED,
)


def mirror_removal_status(admission, handoff):
    """Confirm absence at the relay after the backend has fenced late creation."""
    mapping = CommunityBridgeChannel.objects.filter(
        slack_workspace_id=admission.workspace_id,
        slack_channel_id=admission.channel_id,
        destination_platform="buzz",
        slack_visibility="public",
        audience="community",
    ).first()
    if mapping is None or handoff.get("status") == "no_active_mirror":
        return "unverified"

    deliveries = CommunityBridgeDelivery.objects.filter(
        channel=mapping, source_platform="slack", target_platform="buzz",
        source_channel_id=admission.channel_id, source_message_id=admission.root_message_ts,
        source_parent_message_id="",
    )
    # The queued delete fences future creates. An already claimed create may
    # still deliver, so require proof that none are outstanding.
    if not deliveries.filter(delivery_type="delete").exists():
        return "pending"
    if deliveries.filter(delivery_type="create", status__in=_IN_FLIGHT).exists():
        return "pending"

    links = CommunityBridgeMessageLink.objects.filter(
        channel=mapping, source_platform="slack", destination_platform="buzz",
        source_channel_id=admission.channel_id, source_message_id=admission.root_message_ts,
        destination_channel_id=mapping.destination_channel_id,
    )
    if links.exclude(
        source_author_id=admission.poster_slack_id,
        source_parent_message_id="", destination_parent_message_id="",
    ).exists():
        return "unverified"
    linked_events = list(links.values_list("destination_message_id", flat=True))
    try:
        matches = BuzzBridgeClient.lookup_messages(
            channel_id=mapping.destination_channel_id,
            source_workspace_id=admission.workspace_id,
            source_channel_id=admission.channel_id,
            source_message_ids=[admission.root_message_ts],
            destination_message_ids=linked_events,
        )
    except BuzzBridgeError:
        return "unverified"
    if matches or deliveries.filter(delivery_type="create", status__in=_IN_FLIGHT).exists():
        return "pending"
    if links.filter(Q(source_deleted_at__isnull=True) | Q(destination_deleted_at__isnull=True)).exists():
        # The provider read is already clear. Allow the delete worker to finish
        # its durable link update before a subsequent request reports success.
        return "pending"
    return "confirmed"
