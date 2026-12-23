"""MLAI Wrapped: a member's opt-in request, its private media and its public link.

One row is one member's Wrapped for one calendar year. The uploaded photo, the
finished video and the poster live in private storage under
``wrapped/<request id>/`` (``wrapped_storage``); this row only holds their
object keys and generations. A withdrawn row stays as a tombstone with every
key, name and stat cleared, and a new opt-in creates a new row.
"""

import uuid

from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone


class WrappedRequest(models.Model):
    class State(models.TextChoices):
        MATCHING = "matching", "Finding the member in event photos"
        NEEDS_PHOTO = "needs_photo", "Needs another photo"
        CONFIRM = "confirm", "Waiting for the member to confirm"
        QUEUED = "queued", "Queued"
        MAKING = "making", "Making the video"
        READY = "ready", "Ready"
        NEEDS_ATTENTION = "needs_attention", "An admin has to look"
        FAILED = "failed", "Failed"
        WITHDRAWN = "withdrawn", "Withdrawn"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="wrapped_requests",
    )
    year = models.PositiveSmallIntegerField()
    state = models.CharField(max_length=16, choices=State.choices)
    # The member's name when they opted in (``wrapped_snapshot.display_name``). They cannot edit it here.
    display_name = models.CharField(max_length=310, blank=True)
    # Whether the optional pixel-character consent is in force for this request.
    character = models.BooleanField(default=False)
    consent_version = models.CharField(max_length=80, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    # {"key", "generation", "content_type", "size_bytes"}; null once deleted.
    selfie = models.JSONField(null=True, blank=True)
    selfie_expires_at = models.DateTimeField(null=True, blank=True)

    # What the member's numbers were when they opted in (``wrapped_snapshot``).
    stats = models.JSONField(null=True, blank=True)
    badges = models.JSONField(default=list, blank=True)
    snapshot_at = models.DateTimeField(null=True, blank=True)

    video = models.JSONField(null=True, blank=True)
    poster = models.JSONField(null=True, blank=True)
    # An admin's declared, not yet verified upload of a finished video and poster.
    upload = models.JSONField(null=True, blank=True)

    # Set only while the member has turned the public link on.
    share_code = models.CharField(max_length=32, null=True, blank=True, unique=True)
    shared_at = models.DateTimeField(null=True, blank=True)
    share_views = models.PositiveIntegerField(default=0)
    invite_clicks = models.PositiveIntegerField(default=0)
    reports = models.PositiveIntegerField(default=0)
    report_alerted_at = models.DateTimeField(null=True, blank=True)

    failure_code = models.CharField(max_length=64, blank=True)
    failure_message = models.CharField(max_length=300, blank=True)
    # "" when no admin alert is owed, else the kind still to deliver.
    alert_due = models.CharField(max_length=16, blank=True)

    ready_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # One Wrapped per member per year; withdrawn tombstones don't count.
            models.UniqueConstraint(
                fields=("user", "year"), condition=~Q(state="withdrawn"), name="chat_wrapped_one_per_year",
            ),
        ]
        indexes = [
            models.Index(fields=("state", "created_at"), name="chat_wrapped_queue"),
            models.Index(fields=("selfie_expires_at",), name="chat_wrapped_selfie_expiry"),
        ]


class WrappedEvent(models.Model):
    """Append-only record of who did what to a request. Holds no photo, name or stat."""

    request = models.ForeignKey(WrappedRequest, on_delete=models.CASCADE, related_name="events")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    kind = models.CharField(max_length=32)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=("request", "created_at"), name="chat_wrapped_event_history")]


class WrappedCleanup(models.Model):
    """A storage prefix still to be emptied. Survives the request and the account."""

    prefix = models.CharField(max_length=255, unique=True)
    due = models.DateTimeField(default=timezone.now, db_index=True)


@receiver(pre_delete, sender=WrappedRequest, dispatch_uid="community_chat.wrapped_request_cleanup")
def _schedule_media_removal(sender, instance, **kwargs):
    # Runs inside the caller's transaction, before the cascade loses the id.
    prefix = f"wrapped/{instance.pk}/"
    WrappedCleanup.objects.update_or_create(prefix=prefix, defaults={"due": timezone.now()})
    transaction.on_commit(lambda: _purge(prefix), robust=True)


def _purge(prefix):
    from .wrapped import purge

    purge(prefix)
