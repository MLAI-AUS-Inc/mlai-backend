"""Additive Volunteer records; existing Roo ledger remains authoritative."""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class ScopedRecord(models.Model):
    """Common server-derived community boundary and stable identifier."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    community = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class VolunteerProject(ScopedRecord):
    """A curated public-safe brief, independent from the internal backlog."""

    title = models.CharField(max_length=200)
    purpose = models.CharField(max_length=500)
    description = models.TextField()
    guide = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="volunteer_projects",
    )
    source = models.JSONField(default=dict)
    published = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        indexes = [
            models.Index(
                fields=("community", "published"), name="vol_project_public_idx"
            )
        ]


class VolunteerOpportunity(ScopedRecord):
    """One shared conversation invitation; never an assignment or roster."""

    project = models.ForeignKey(
        VolunteerProject,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="opportunities",
    )
    event_id = models.CharField(max_length=200, blank=True)
    kind = models.CharField(
        max_length=16, choices=(("event", "Event"), ("project", "Project"))
    )
    action_key = models.CharField(max_length=64)
    title = models.CharField(max_length=200)
    purpose = models.CharField(max_length=500)
    description = models.TextField()
    learning = models.CharField(max_length=500, blank=True)
    guide = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="guided_volunteer_opportunities",
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="reviewed_volunteer_opportunities",
    )
    source = models.JSONField(default=dict)
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    reward_microroo = models.PositiveBigIntegerField()
    reward_max_microroo = models.PositiveBigIntegerField()
    recommended_level = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(
        max_length=16,
        default="open",
        choices=(("open", "Open"), ("closed", "Closed"), ("archived", "Archived")),
    )
    audience = models.CharField(max_length=16, default="community")
    version = models.PositiveIntegerField(default=1)

    class Meta:
        indexes = [
            models.Index(
                fields=("community", "status", "event_id"),
                name="vol_opportunity_feed_idx",
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("community", "event_id"),
                condition=Q(kind="event") & ~Q(event_id=""),
                name="vol_one_opportunity_per_event",
            ),
            models.CheckConstraint(
                check=Q(reward_max_microroo__gte=F("reward_microroo")),
                name="vol_reward_range_valid",
            ),
        ]


class VolunteerMemberState(ScopedRecord):
    """Audited historical opening and per-member serialisation point."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="volunteer_states",
    )
    historical_microroo = models.PositiveBigIntegerField(null=True, blank=True)
    historical_ledger_cutoff = models.PositiveBigIntegerField(default=0)
    reconciled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reconciled_volunteer_states",
    )
    reconciliation_note = models.TextField(blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)
    # Stored by the one-record calculation; empty until that flag is on.
    level = models.PositiveSmallIntegerField(null=True, blank=True)
    highest_level = models.PositiveSmallIntegerField(null=True, blank=True)
    level_policy = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("community", "user"), name="vol_member_community_unique"
            )
        ]


class VolunteerRecognition(ScopedRecord):
    """Private, source-backed completed work and its append-only decision trail."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="volunteer_recognitions",
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="volunteer_review_queue",
    )
    opportunity = models.ForeignKey(
        VolunteerOpportunity,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recognitions",
    )
    outcome_key = models.CharField(max_length=255)
    action_key = models.CharField(max_length=64)
    source = models.JSONField(default=dict)
    policy_snapshot = models.JSONField(default=dict)
    occurred_at = models.DateTimeField()
    note = models.TextField(blank=True)
    evidence = models.TextField(blank=True)
    status = models.CharField(max_length=20, default="pending")
    version = models.PositiveIntegerField(default=1)
    reward_microroo = models.PositiveBigIntegerField(default=0)
    # Points toward level, kept apart from the Roo paid. Empty means "the same
    # as reward_microroo", which is what every row before this field means.
    level_microroo = models.PositiveBigIntegerField(null=True, blank=True)
    ledger = models.OneToOneField(
        "roo.Ledger",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="volunteer_recognition",
    )
    review_history = models.JSONField(default=list)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("community", "user", "outcome_key"),
                name="vol_recognition_outcome_unique",
            )
        ]
        indexes = [
            models.Index(
                fields=("community", "user", "status", "created_at"),
                name="vol_recognition_member_idx",
            ),
            models.Index(fields=("reviewer", "status"), name="vol_review_queue_idx"),
        ]


# Retired v5 wallet bonuses (Nov 2026). Rows are financial history; never written again.
LEGACY_LEVEL_BONUS_KEYS = tuple(f"level_{n}" for n in range(1, 7))


class VolunteerMilestone(ScopedRecord):
    """A stable once-only bonus identity independent of policy versions."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="volunteer_milestones",
    )
    level_key = models.CharField(max_length=64)
    ledger = models.OneToOneField(
        "roo.Ledger",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="volunteer_milestone",
    )
    recognition = models.ForeignKey(
        VolunteerRecognition,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="milestones",
    )
    reached_at = models.DateTimeField()
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("community", "user", "level_key"),
                name="vol_milestone_once_unique",
            )
        ]


class VolunteerAttendance(ScopedRecord):
    """A verified check-in; registration and interest are never attendance."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="volunteer_attendances",
    )
    event_id = models.CharField(max_length=200)
    checked_in_at = models.DateTimeField()
    source_id = models.CharField(max_length=255)
    verifier = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="verified_volunteer_attendances",
    )
    reason = models.TextField(blank=True)
    audit_history = models.JSONField(default=list)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("community", "user", "event_id"),
                name="vol_attendance_event_unique",
            )
        ]


class VolunteerSourceReceipt(ScopedRecord):
    """Durable authoritative metadata and retry state; never client telemetry."""

    source_key = models.CharField(max_length=255)
    origin = models.CharField(max_length=64)
    kind = models.CharField(max_length=32)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="volunteer_source_receipts",
    )
    target = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="volunteer_received_sources",
    )
    source = models.JSONField(default=dict)
    metadata = models.JSONField(default=dict)
    occurred_at = models.DateTimeField()
    status = models.CharField(max_length=20, default="pending")
    error = models.CharField(max_length=120, blank=True)
    recognition = models.ForeignKey(
        VolunteerRecognition,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="source_receipts",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("community", "source_key"), name="vol_source_origin_unique"
            )
        ]
        indexes = [
            models.Index(
                fields=("community", "kind", "status"), name="vol_source_processing_idx"
            ),
            models.Index(fields=("actor", "occurred_at"), name="vol_source_actor_idx"),
            # The badge digest's "awarded yesterday" read and the reversal pass.
            models.Index(
                fields=("community", "origin", "kind", "status", "occurred_at"),
                name="vol_badge_scan_idx",
            ),
        ]


class VolunteerOpeningEntry(ScopedRecord):
    """One reviewed piece of a member's opening balance, written by the back-fill.

    Replaces the single historical opening number. A unique source key per
    community means a re-run can never count the same evidence twice. Rows are
    reversed, never deleted, so the trail stays auditable.
    """

    EVIDENCE_CLASSES = (
        ("A", "Recorded by a system"),
        ("B", "Recorded and checked by a person"),
        ("C", "Claimed by the member"),
        ("D", "Declared role baseline, checked by two people"),
        ("carried_over", "Carried over from the seven-level system"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="volunteer_opening_entries",
    )
    amount_microroo = models.PositiveBigIntegerField()
    # True when the work was paid, False when unpaid, empty when not known.
    paid = models.BooleanField(null=True, blank=True)
    evidence_class = models.CharField(max_length=16, choices=EVIDENCE_CLASSES)
    source = models.CharField(max_length=64)
    source_key = models.CharField(max_length=255)
    evidence = models.JSONField(default=dict)
    occurred_at = models.DateTimeField(null=True, blank=True)
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="added_volunteer_opening_entries",
    )
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversed_volunteer_opening_entries",
    )
    reversal_reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("community", "source_key"), name="vol_opening_source_unique"
            ),
            models.CheckConstraint(
                check=Q(amount_microroo__gt=0), name="vol_opening_amount_positive"
            ),
            models.CheckConstraint(
                check=Q(evidence_class__in=("A", "B", "C", "D", "carried_over")),
                name="vol_opening_class_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=("community", "user", "reversed_at"),
                name="vol_opening_member_idx",
            )
        ]


class ChatIntroWelcome(models.Model):
    """Roo's once-only Slack welcome for an intro written in MLAI Chat.

    Chat intros are rewarded by the Volunteer receipt pipeline, not by Roo, so
    Roo never sees them. One row per approved intro recognition records the
    claim and the posted Slack reply so a retry never welcomes twice.
    """

    STATUS_PENDING = "pending"
    STATUS_SENT = "sent"

    recognition = models.OneToOneField(
        VolunteerRecognition,
        on_delete=models.CASCADE,
        related_name="chat_intro_welcome",
    )
    slack_channel_id = models.CharField(max_length=100)
    slack_thread_ts = models.CharField(max_length=100)
    slack_message_ts = models.CharField(max_length=100, blank=True, default="")
    status = models.CharField(max_length=20, default=STATUS_PENDING)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class BadgeRuleState(ScopedRecord):
    """Cursor and health of one badge rule (one row per rule per community).

    ``(cursor_at, cursor_pk)`` is the last processed source row, on the time the
    rule's condition became true. ``cursor_pk`` is the source pk as a string,
    converted back with the rule's ``pk_field.to_python()`` so integer and UUID
    pks compare as their own type; ``None`` means "from the start of
    ``cursor_at``". ``live_from`` is set only by the reviewed backfill apply;
    while it is null the rule stays in shadow mode.
    """

    rule_id = models.CharField(max_length=64)
    rule_version = models.PositiveIntegerField()
    cursor_at = models.DateTimeField(null=True)
    cursor_pk = models.CharField(max_length=64, null=True, blank=True)
    cursor_mode = models.CharField(max_length=10, default="shadow")
    live_from = models.DateTimeField(null=True)
    initialised_at = models.DateTimeField()
    last_run_at = models.DateTimeField(null=True)
    last_hit_at = models.DateTimeField(null=True)
    last_error_code = models.CharField(max_length=64, blank=True)
    reversal_cursor_pk = models.CharField(max_length=64, blank=True)
    state_scan_pk = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("community", "rule_id"), name="badge_rule_state_unique")
        ]


class BadgeDigestRun(ScopedRecord):
    """One built daily badge report per Melbourne date (ids and names only, bounded)."""

    local_date = models.DateField()
    mode = models.CharField(max_length=10)
    payload = models.JSONField()
    complete = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("community", "local_date"), name="badge_digest_run_unique")
        ]


class MemberPhotoChoice(models.Model):
    """When the member last chose their own profile photo (Auto+ ``profile.complete`` evidence).

    Written only when the member changes their photo through the account
    profile, never for a photo copied from Slack. Kept off ``core.User`` so the
    user table does not gain a column: rewound migration tests load the real
    user model against an older schema.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="member_photo_choice"
    )
    chosen_at = models.DateTimeField()
