"""Owned video drafts, published pointers and post-commit object cleanup."""
import uuid

from django.db import models
from django.utils import timezone


class MentorIntroVersion(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    mentor = models.ForeignKey('mentoring.MentorProfile', on_delete=models.CASCADE, related_name='intro_versions')
    client_request_id = models.UUIDField()
    content_type = models.CharField(max_length=100)
    size_bytes = models.PositiveIntegerField()
    capture = models.BooleanField(default=False)
    state = models.CharField(max_length=24, default='awaiting_upload')
    source_generation = models.CharField(max_length=32, blank=True)
    source_width = models.PositiveIntegerField(default=0)
    source_height = models.PositiveIntegerField(default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    crop = models.JSONField(null=True)
    manifest = models.JSONField(default=dict)
    captions = models.JSONField(default=list)
    caption_language = models.CharField(max_length=32, blank=True)
    silent = models.BooleanField(default=False)
    error_code = models.CharField(max_length=60, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    claim = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    next_attempt = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('mentor', 'client_request_id'), name='mentor_intro_request_uniq')]
        indexes = [models.Index(fields=('state', 'next_attempt'), name='mentor_intro_work_due'),
                   models.Index(fields=('mentor', 'created_at'), name='mentor_intro_history')]


class MentorIntroState(models.Model):
    mentor = models.OneToOneField('mentoring.MentorProfile', on_delete=models.CASCADE, primary_key=True,
                                  related_name='intro_state')
    draft = models.ForeignKey(MentorIntroVersion, null=True, on_delete=models.SET_NULL, related_name='+')
    published = models.ForeignKey(MentorIntroVersion, null=True, on_delete=models.SET_NULL, related_name='+')
    revision = models.PositiveBigIntegerField(default=0)


class MentorIntroCleanup(models.Model):
    prefix = models.CharField(max_length=255, unique=True)
    due = models.DateTimeField(default=timezone.now, db_index=True)
