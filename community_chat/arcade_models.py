"""Canonical identities and durable usage for the MLAI Arcade promotion."""

from django.conf import settings
from django.db import models
from django.db.models import Q


class ArcadeParticipant(models.Model):
    """Usage stays with the person when reviewed accounts are linked or merged."""

    community = models.CharField(max_length=255)
    played = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(played__lte=2), name="arcade_person_play_cap")]


class ArcadeAccount(models.Model):
    """A single verified or provisional account binding within a community."""

    participant = models.ForeignKey(ArcadeParticipant, on_delete=models.CASCADE, related_name="accounts")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    community = models.CharField(max_length=255)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("community", "user"), name="arcade_account_uniq")]


class ArcadeBusiness(models.Model):
    """A staff-established business, independent of account and workspace IDs."""

    community = models.CharField(max_length=255)
    key = models.CharField(max_length=100)
    welcome_used = models.PositiveSmallIntegerField(default=0)
    successor = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("community", "key"), name="arcade_business_key_uniq"),
            models.CheckConstraint(condition=Q(welcome_used__lte=2), name="arcade_business_welcome_cap"),
        ]


class ArcadeWorkspace(models.Model):
    """An independently reviewed organisation-to-business binding."""

    organization = models.ForeignKey("organizations.Organization", on_delete=models.CASCADE)
    business = models.ForeignKey(ArcadeBusiness, on_delete=models.PROTECT)
    domain = models.CharField(max_length=255, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("organization",), name="arcade_workspace_uniq"),
        ]


class ArcadeVerification(models.Model):
    """The account's review for one startup or its community participation."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        REVOKED = "revoked", "Revoked"

    account = models.ForeignKey(ArcadeAccount, on_delete=models.CASCADE)
    # Zero means the community route. An organisation ID survives workspace
    # deletion for audit but can never establish eligibility on its own.
    scope = models.PositiveBigIntegerField(default=0)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    address_digest = models.CharField(max_length=64, blank=True)
    evidence_digest = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("account", "scope"), name="arcade_verification_scope_uniq"),
            models.UniqueConstraint(
                fields=("evidence_digest",),
                condition=Q(scope=0, status="approved") & ~Q(evidence_digest=""),
                name="arcade_person_evidence_uniq",
            ),
        ]
        indexes = [models.Index(fields=("status", "requested_at"), name="arcade_review_queue_idx")]
