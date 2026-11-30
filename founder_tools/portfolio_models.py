"""Private operational records for the startup portfolio."""

import uuid

from django.conf import settings
from django.db import models

ORG = "organizations.Organization"
USER = settings.AUTH_USER_MODEL


class PortfolioWeek(models.Model):
    organization = models.ForeignKey(ORG, on_delete=models.CASCADE)
    week = models.DateField()
    version = models.CharField(max_length=40)
    evidence = models.JSONField(default=dict)
    refreshed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("organization", "week", "version"), name="portfolio_week_once",
        )]
        indexes = [models.Index(fields=("week", "version"), name="portfolio_week_version")]


class PortfolioAssignment(models.Model):
    organization = models.OneToOneField(ORG, on_delete=models.CASCADE, primary_key=True)
    assignee = models.ForeignKey(USER, null=True, on_delete=models.SET_NULL)
    version = models.PositiveIntegerField(default=0)


class PortfolioFollowUp(models.Model):
    organization = models.ForeignKey(ORG, on_delete=models.CASCADE)
    episode = models.CharField(max_length=180)
    state = models.CharField(max_length=16)
    snoozed_until = models.DateTimeField(null=True)
    version = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("organization", "episode"), name="portfolio_episode_once")]


class PortfolioInteraction(models.Model):
    organization = models.ForeignKey(ORG, on_delete=models.CASCADE)
    actor = models.ForeignKey(USER, null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=20)
    text = models.TextField(blank=True)
    channel = models.CharField(max_length=20, blank=True)
    occurred_at = models.DateTimeField()
    key = models.UUIDField(default=uuid.uuid4)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("organization", "key"), name="portfolio_interaction_once")]
        indexes = [models.Index(fields=("organization", "occurred_at"), name="portfolio_interaction_time")]


class PortfolioBlocker(models.Model):
    organization = models.ForeignKey(ORG, on_delete=models.CASCADE)
    author = models.ForeignKey(USER, null=True, on_delete=models.SET_NULL)
    month = models.DateField()
    category = models.CharField(max_length=20, blank=True)
    text = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("organization", "month"), name="portfolio_blocker_month")]


class PortfolioReminder(models.Model):
    organization = models.ForeignKey(ORG, on_delete=models.CASCADE)
    recipient = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="+")
    requester = models.ForeignKey(USER, null=True, on_delete=models.SET_NULL, related_name="+")
    month = models.DateField()
    batch = models.UUIDField()
    state = models.CharField(max_length=20)
    reason = models.CharField(max_length=80, blank=True)
    provider_id = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("organization", "recipient", "month"), name="portfolio_reminder_recipient_month",
        )]
        indexes = [
            models.Index(fields=("state", "created_at"), name="portfolio_reminder_queue"),
            models.Index(fields=("recipient", "sent_at"), name="portfolio_reminder_cooldown"),
            models.Index(fields=("batch",), name="portfolio_reminder_batch"),
        ]
