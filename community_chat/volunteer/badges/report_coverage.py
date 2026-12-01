"""Source coverage through the daily report's evidence cutoff."""

from datetime import timedelta

from django.db.models import Q

from ..access import community_id
from ..models import BadgeRuleState
from . import relay_directory, relay_facts, slack_facts
from .rules.chat import native_configured


def source_coverage(cutoff, now):
    """Count eligible public room epochs and scans through the cutoff using bounded queries."""
    coverage = {}
    freshness = now - timedelta(hours=26)
    if slack_facts.enabled():
        scopes = slack_facts.scopes()
        directory = scopes.filter(room_id="", covered_through__gte=max(cutoff, freshness)).exists()
        rooms = scopes.exclude(room_id="").filter(public_from__lt=cutoff).filter(
            Q(withdrawn_at__isnull=True) | Q(withdrawn_at__gte=cutoff)
        )
        coverage["slack"] = {
            "rooms": rooms.count(),
            "scanned": rooms.filter(covered_through__gte=cutoff).count(),
            "directory_ready": directory,
        }
    if native_configured():
        epochs = {
            f"relay.health.{room}": epoch
            for room, (_, epoch) in relay_facts.active_public_scopes().items()
            if epoch < cutoff
        }
        frontiers = BadgeRuleState.objects.filter(
            community=community_id(), rule_id__in=epochs, cursor_at__gte=cutoff,
            cursor_pk__in=relay_facts.CHANNEL_TYPES,
        ).values_list("rule_id", "initialised_at")
        coverage["native"] = {
            "rooms": len(epochs),
            "scanned": sum(epochs[key] == epoch for key, epoch in frontiers),
            "directory_ready": relay_directory.directory_status(cutoff) in ("ready", "explicit"),
        }
    return coverage
