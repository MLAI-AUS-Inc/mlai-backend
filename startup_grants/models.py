"""One row per daily grants scan: who was researched, what was found, what was posted."""
from django.db import models


class GrantScanRun(models.Model):
    """A daily scan moves researching -> matching -> posted | ready | no_matches | failed.

    Each step only submits or polls an OpenAI background response, so the shared
    scheduler loop is never held while the research runs.
    """

    RESEARCHING = "researching"
    MATCHING = "matching"
    READY = "ready"  # preview kept, nothing posted (posting switched off)
    POSTING = "posting"  # claimed for the Slack send; never posted twice
    POSTED = "posted"
    NO_MATCHES = "no_matches"
    FAILED = "failed"
    OPEN_STATUSES = (RESEARCHING, MATCHING)
    STATUS_CHOICES = [(value, value) for value in (RESEARCHING, MATCHING, READY, POSTING, POSTED, NO_MATCHES, FAILED)]

    run_date = models.DateField(db_index=True)
    trigger_source = models.CharField(max_length=32, default="daily_scheduler")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=RESEARCHING, db_index=True)
    post_to_slack = models.BooleanField(default=False)
    # [{"company_id", "name", "response_id"}] for the 1-2 startups researched.
    picked = models.JSONField(default=list, blank=True)
    match_response_id = models.CharField(max_length=128, blank=True, default="")
    # Opportunities that passed the fit, deadline and repost checks.
    opportunities = models.JSONField(default=list, blank=True)
    # Final post items: opportunity plus every startup tagged under it.
    matches = models.JSONField(default=list, blank=True)
    message_text = models.TextField(blank=True, default="")
    slack_channel = models.CharField(max_length=64, blank=True, default="")
    slack_ts = models.CharField(max_length=64, blank=True, default="")
    # Slack user IDs of tagged founders outside the channel who got a DM pointer.
    dm_sent = models.JSONField(default=list, blank=True)
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Grant scan {self.run_date} ({self.status})"
