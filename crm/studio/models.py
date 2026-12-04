"""Relational records for staff-managed Studio sales."""
import uuid

from django.conf import settings
from django.db import models

from crm.models import Contact, TimestampedRecord


class AccountKind(models.TextChoices):
    BUSINESS = "business", "Business"
    NONPROFIT = "nonprofit", "Nonprofit"
    PUBLIC_SECTOR = "public_sector", "Public sector"
    OTHER = "other", "Other"


class AccountLifecycle(models.TextChoices):
    PROSPECT = "prospect", "Prospect"
    CLIENT = "client", "Client"
    FORMER_CLIENT = "former_client", "Former client"
    PARTNER = "partner", "Partner"


class ContactRole(models.TextChoices):
    ENQUIRER = "enquirer", "Enquirer"
    CHAMPION = "champion", "Champion"
    DECISION_MAKER = "decision_maker", "Decision maker"
    TECHNICAL = "technical", "Technical contact"
    BILLING = "billing", "Billing contact"
    OTHER = "other", "Other"


class IntakeSource(models.TextChoices):
    EMAIL = "email", "Email"
    DISCOVERY_CALL = "discovery_call", "Discovery call"
    REFERRAL = "referral", "Referral"


class DealStage(models.TextChoices):
    NEW = "new", "New"
    DISCOVERY = "discovery", "Discovery"
    SCOPING = "scoping", "Scoping"
    PROPOSAL = "proposal_sent", "Proposal sent"
    WON = "won", "Won"
    LOST = "lost", "Lost"


class PricingBasis(models.TextChoices):
    FIXED = "fixed", "Fixed"
    MONTHLY = "monthly", "Monthly"
    ANNUAL = "annual", "Annual"


class StudioAccount(TimestampedRecord):
    name = models.CharField(max_length=300)
    domain = models.CharField(max_length=253, blank=True)
    kind = models.CharField(max_length=20, choices=AccountKind.choices, default=AccountKind.BUSINESS)
    lifecycle = models.CharField(max_length=20, choices=AccountLifecycle.choices, default=AccountLifecycle.PROSPECT)
    contacts = models.ManyToManyField(Contact, through="StudioAccountContact", related_name="studio_accounts")

    class Meta:
        ordering = ("name", "id")


class StudioAccountContact(TimestampedRecord):
    account = models.ForeignKey(StudioAccount, on_delete=models.CASCADE, related_name="contact_roles")
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name="studio_account_roles")
    role = models.CharField(max_length=25, choices=ContactRole.choices)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("account", "contact", "role"), name="crm_studio_acct_contact_role",
        )]


class StudioDeal(TimestampedRecord):
    title = models.CharField(max_length=300)
    account = models.ForeignKey(StudioAccount, null=True, blank=True, on_delete=models.PROTECT, related_name="deals")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="studio_deals")
    stage = models.CharField(max_length=20, choices=DealStage.choices, default=DealStage.NEW)
    source = models.CharField(max_length=20, choices=IntakeSource.choices)
    next_action = models.CharField(max_length=300, blank=True)
    next_action_on = models.DateField(null=True, blank=True)
    expected_close_on = models.DateField(null=True, blank=True)
    budget_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    budget_currency = models.CharField(max_length=3, blank=True)
    proposal_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    proposal_currency = models.CharField(max_length=3, blank=True)
    pricing_basis = models.CharField(max_length=12, choices=PricingBasis.choices, blank=True)
    win_reference = models.CharField(max_length=500, blank=True)
    loss_reason = models.CharField(max_length=500, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    delivery_project_url = models.URLField(max_length=500, blank=True)
    revision = models.PositiveIntegerField(default=1)
    contacts = models.ManyToManyField(Contact, through="StudioDealContact", related_name="studio_deals")

    class Meta:
        ordering = ("-created_at", "-id")
        indexes = [
            models.Index(fields=("stage", "next_action_on"), name="crm_studio_stage_followup"),
            models.Index(fields=("owner", "stage"), name="crm_studio_owner_stage"),
            models.Index(fields=("expected_close_on",), name="crm_studio_expected_close"),
        ]


class StudioDealContact(TimestampedRecord):
    deal = models.ForeignKey(StudioDeal, on_delete=models.CASCADE, related_name="contact_roles")
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name="studio_deal_roles")
    role = models.CharField(max_length=25, choices=ContactRole.choices)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("deal", "contact", "role"), name="crm_studio_deal_contact_role",
        )]


class StudioIntake(TimestampedRecord):
    deal = models.ForeignKey(StudioDeal, on_delete=models.PROTECT, related_name="intakes")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    source = models.CharField(max_length=20, choices=IntakeSource.choices)
    source_reference = models.CharField(max_length=500, blank=True)
    summary = models.TextField(max_length=5000)
    request_key = models.UUIDField(default=uuid.uuid4, unique=True)
    request_fingerprint = models.CharField(max_length=64)


class StudioActivity(TimestampedRecord):
    deal = models.ForeignKey(StudioDeal, on_delete=models.PROTECT, related_name="activity")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=30)
    changes = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")


class StudioNote(TimestampedRecord):
    deal = models.ForeignKey(StudioDeal, on_delete=models.PROTECT, related_name="notes")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    body = models.TextField(max_length=5000)

    class Meta:
        ordering = ("-created_at", "-id")


class StudioSalesEmail(TimestampedRecord):
    deal = models.ForeignKey(StudioDeal, on_delete=models.PROTECT, related_name="sales_emails")
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    recipient = models.EmailField(max_length=254)
    sender = models.EmailField(max_length=254)
    reply_to = models.EmailField(max_length=254)
    subject = models.CharField(max_length=200)
    body = models.TextField(max_length=10000)
    request_key = models.UUIDField(unique=True)
    status = models.CharField(max_length=20, default="queued")
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True, db_index=True)
    provider_id = models.CharField(max_length=255, blank=True, db_index=True)
    failure_code = models.CharField(max_length=120, blank=True)
