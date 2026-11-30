"""Volunteer operations only; learning authority lives in training.models."""
import uuid
from django.conf import settings
from django.db import models
from django.db.models import Q

class Scoped(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    community = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        abstract = True
        default_permissions = ()


class VolunteerAvailability(Scoped):
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="volunteer_availability")
    status = models.CharField(max_length=16,default="not_provided")
    timezone = models.CharField(max_length=64,default="UTC")
    windows = models.JSONField(default=list)
    revision = models.PositiveIntegerField(default=1)
    class Meta:
        db_table = "vol_training_availability"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("community","user"),name="vol_availability_unique"),
            models.CheckConstraint(condition=Q(status__in=("not_provided","provided","unavailable"),revision__gte=1),name="vol_availability_valid")]
        indexes = [models.Index(fields=("community","status"),name="vol_availability_lookup")]


Availability = VolunteerAvailability


class VolunteerTrainingRestriction(Scoped):
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="volunteer_training_restrictions")
    scope = models.CharField(max_length=24,default="training_invitation")
    active = models.BooleanField(default=True)
    reason = models.TextField()
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="decided_volunteer_training_restrictions")
    decided_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True,blank=True)
    lifted_by = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="lifted_volunteer_training_restrictions")
    lifted_at = models.DateTimeField(null=True,blank=True)
    revision = models.PositiveIntegerField(default=1)
    class Meta:
        db_table = "vol_training_restriction"
        default_permissions = ()
        constraints = [models.CheckConstraint(condition=Q(scope="training_invitation",revision__gte=1)&~Q(reason=""),name="vol_training_restrict_valid"),
            models.UniqueConstraint(fields=("community","user","scope"),condition=Q(active=True),name="vol_active_training_restrict")]
        indexes = [models.Index(fields=("community","user","active"),name="vol_training_restrict_lookup")]


Restriction = VolunteerTrainingRestriction


class EventVolunteerBriefing(Scoped):
    event_id = models.CharField(max_length=200)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="owned_volunteer_briefings")
    venue = models.TextField(blank=True)
    access_notes = models.TextField(blank=True)
    arrival_checkin = models.TextField(blank=True)
    supplies = models.TextField(blank=True)
    run_sheet_url = models.URLField(max_length=2000,blank=True)
    task_sheet_url = models.URLField(max_length=2000,blank=True)
    lead_and_backups = models.JSONField(default=list)
    incident_route = models.TextField(blank=True)
    instructions = models.TextField(blank=True)
    reviewed_at = models.DateTimeField(null=True,blank=True)
    published = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="updated_volunteer_briefings")
    class Meta:
        db_table = "vol_event_briefing"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("community","event_id"),name="vol_event_briefing_unique"),
            models.CheckConstraint(condition=~Q(event_id="")&Q(revision__gte=1),name="vol_event_briefing_valid")]
        indexes = [models.Index(fields=("community","published","event_id"),name="vol_event_briefing_lookup")]


EventBriefing = EventVolunteerBriefing


class EventVolunteerBriefingAccess(models.Model):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    briefing = models.ForeignKey(EventBriefing,on_delete=models.PROTECT,related_name="reader_access")
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="volunteer_briefing_access")
    granted_by = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="granted_volunteer_briefing_access")
    granted_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True,blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="revoked_volunteer_briefing_access")
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        db_table = "vol_event_briefing_access"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("briefing","user"),name="vol_event_briefing_reader")]
        indexes = [models.Index(fields=("briefing","revoked_at"),name="vol_briefing_reader_lookup")]


BriefingAccess = EventVolunteerBriefingAccess


