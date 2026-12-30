"""The three tables behind a founder's website.

``WebsiteConnection`` stays the only place for the repository, the branch, the address and whose access it is. A website
is looked after by this app when it has a ``WebsiteSetup``, and nothing else decides that.
"""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


class WebsiteSetup(models.Model):
    """What we know about one website, and how an article is put on it."""

    connection = models.OneToOneField("content_factory.WebsiteConnection", primary_key=True, on_delete=models.CASCADE,
                                      related_name="website_setup")
    facts = models.JSONField(default=dict, blank=True, help_text="Its host, how it is built, and where its articles are.")
    method = models.JSONField(default=dict, blank=True, help_text="The saved steps that put one article on it, without a model.")
    method_version = models.PositiveIntegerField(default=0, help_text="Goes up each time the steps are saved.")
    look = models.BinaryField(null=True, blank=True, help_text="How an article looks there, compressed, for the review page.")
    prepared_commit = models.CharField(max_length=64, blank=True, default="", help_text="What the steps were last proved on.")
    prepared_at = models.DateTimeField(null=True, blank=True)
    notes = models.JSONField(default=str, blank=True, help_text="What was learnt while connecting it, for the next time.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"The website of connection {self.pk}"


class WebsiteChange(models.Model):
    """One thing we did, or are about to do, to a founder's repository, with every file before and after."""

    SETUP, ARTICLE, ARTICLE_EDIT, REMOVAL = KINDS = "setup", "article", "article_edit", "removal"
    WAITING, PUBLISHING, LIVE, TAKEN_BACK, DROPPED = STATES = "waiting", "publishing", "live", "taken_back", "dropped"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey("content_factory.WebsiteConnection", on_delete=models.CASCADE, related_name="website_changes")
    number = models.PositiveIntegerField(help_text="In the order we made them, for one website.")
    kind = models.CharField(max_length=16, choices=[(kind, kind) for kind in KINDS])
    article_id = models.CharField(max_length=64, blank=True, default="")
    article_version = models.CharField(max_length=100, blank=True, default="")
    replaces = models.UUIDField(null=True, blank=True, help_text="The change before this one, for an edit of a live article.")
    takes_out = models.JSONField(default=list, blank=True, help_text="The changes a removal took out.")
    on_top_of = models.JSONField(default=list, blank=True, help_text="Changes that were still waiting when this one was made.")
    state = models.CharField(max_length=16, choices=[(state, state) for state in STATES], default=WAITING,
                             help_text="Live means: in the founder's branch.")
    made = models.JSONField(default=dict, blank=True, help_text="The commit it was made on, its files and its pages.")
    checked = models.JSONField(default=dict, blank=True, help_text="What the checks said, and about which commit and files.")
    approved = models.JSONField(default=dict, blank=True, help_text="Who pressed Publish, when, and on what.")
    landed = models.JSONField(default=dict, blank=True, help_text="How it really went in.")
    contents = models.BinaryField(blank=True, default=b"", help_text="The bytes of its files by their Git name, compressed.")
    imported = models.BooleanField(default=False, help_text="Made on the older path, and written down afterwards.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["connection", "number"], name="website_change_number")]
        ordering = ["connection", "number"]

    def __str__(self):
        return f"{self.number} {self.kind} {self.state} ({self.connection_id})"


class WebsiteJob(models.Model):
    """One piece of work on one website. ``queue.py`` is the only place that writes here."""

    CONNECT, CHECK, PUBLISH, REMOVE, DISCONNECT = KINDS = "connect", "check", "publish", "remove", "disconnect"
    QUEUED, WORKING, NEEDS_FOUNDER, NEEDS_US, DONE, CANCELLED = STATES = (
        "queued", "working", "needs_founder", "needs_us", "done", "cancelled")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey("content_factory.WebsiteConnection", on_delete=models.CASCADE, related_name="website_jobs")
    kind = models.CharField(max_length=16, choices=[(kind, kind) for kind in KINDS])
    state = models.CharField(max_length=16, choices=[(state, state) for state in STATES], default=QUEUED)
    about = models.JSONField(default=list, blank=True, help_text="What it is about. Asking for the same again finds this job.")
    request = models.JSONField(default=dict, blank=True, help_text="What was asked for, as the worker gets it.")
    step = models.CharField(max_length=200, blank=True, default="", help_text="What is happening now, in the founder's words.")
    saved = models.JSONField(default=dict, blank=True, help_text="What the next attempt starts from. Up to 8 MB, so never in a list.")
    result = models.JSONField(default=dict, blank=True)
    problem = models.CharField(max_length=40, blank=True, default="", help_text="Why it waits or ended. words.py has the sentence.")
    problem_words = models.TextField(blank=True, default="", help_text="The details, for our staff.")
    link = models.CharField(max_length=1000, blank=True, default="", help_text="Where the founder can do something about it.")
    stop = models.CharField(max_length=16, blank=True, default="", help_text="Set when somebody asked a working job to end.")
    attempts = models.PositiveSmallIntegerField(default=0, help_text="Turns in a row that did not end well.")
    worker = models.CharField(max_length=100, blank=True, default="")
    lease_until = models.DateTimeField(null=True, blank=True)
    not_before = models.DateTimeField(null=True, blank=True)
    asked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    told = models.CharField(max_length=40, blank=True, default="", help_text="What people were last told about it: a problem, or done.")
    usd = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["connection"], condition=Q(state="working"), name="website_one_working_job")]
        indexes = [models.Index(fields=["state", "not_before"], name="website_job_due")]

    def __str__(self):
        return f"{self.kind} {self.state} ({self.pk})"
