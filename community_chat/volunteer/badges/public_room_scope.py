"""Durable, actorless public-room authority for community badge evidence."""
from django.db import models

from ..models import ScopedRecord


class BadgePublicRoomScope(ScopedRecord):
    """The current provider epoch. A blank room is the workspace discovery cursor."""

    provider = models.CharField(max_length=16)
    workspace = models.CharField(max_length=100)
    room_id = models.CharField(max_length=100, blank=True)
    room_kind = models.CharField(max_length=24, blank=True)
    scope_token = models.CharField(max_length=100, blank=True)
    public_from = models.DateTimeField(null=True)
    withdrawn_at = models.DateTimeField(null=True)
    observed_at = models.DateTimeField(null=True)
    seen_at = models.DateTimeField(null=True)
    covered_through = models.DateTimeField(null=True)
    next_scan_at = models.DateTimeField(null=True)
    binding = models.JSONField(default=dict)
    state = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("community", "provider", "workspace", "room_id"), name="badge_public_room_scope_unique",
        )]
        indexes = [models.Index(fields=("community", "provider", "workspace", "next_scan_at"),
                                name="badge_room_scan_due_idx")]
