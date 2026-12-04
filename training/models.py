"""Shared programme learning state. No migration has been approved or created."""
import uuid
from django.conf import settings
from django.db import models
from django.db.models import Q
from .contracts import TrainingError


class AppendOnlyQuerySet(models.QuerySet):
    def update(self,**kwargs):raise TrainingError("immutable_training_record",409)
    def delete(self):raise TrainingError("immutable_training_record",409)


class AppendOnly(models.Model):
    objects = AppendOnlyQuerySet.as_manager()
    def save(self,*args,**kwargs):
        if type(self).objects.filter(pk=self.pk).exists():raise TrainingError("immutable_training_record",409)
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise TrainingError("immutable_training_record",409)
    class Meta:
        abstract = True
        default_permissions = ()


class Scoped(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    programme = models.ForeignKey("Programme", on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        abstract = True
        default_permissions = ()


class Programme(models.Model):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    community = models.CharField(max_length=255)
    slug = models.SlugField(max_length=64)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    enabled = models.BooleanField(default=False)
    listed = models.BooleanField(default=False)
    policy = models.CharField(max_length=64,default="standard_v1")
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        db_table="training_programme"
        default_permissions=()
        constraints=[models.UniqueConstraint(fields=("community","slug"),name="learn_programme_unique"),
            models.CheckConstraint(condition=~Q(slug="") & ~Q(title="") & Q(revision__gte=1),name="learn_programme_valid")]


class ProgrammeCapabilityGrant(Scoped):
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="learning_capabilities")
    capability=models.CharField(max_length=64)
    granted_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="learning_grants_issued")
    revoked_at=models.DateTimeField(null=True,blank=True)
    class Meta:
        db_table="training_programme_grant"
        default_permissions=()
        constraints=[models.UniqueConstraint(fields=("programme","user","capability"),name="learn_grant_unique"),
            models.CheckConstraint(condition=~Q(capability=""),name="learn_grant_valid")]


class Course(Scoped):
    key = models.CharField(max_length=64)
    kind = models.CharField(max_length=16,default="course")
    title = models.CharField(max_length=200)
    active_version = models.ForeignKey("CourseVersion", null=True, blank=True, on_delete=models.PROTECT, related_name="active_for_tracks")
    revision = models.PositiveIntegerField(default=1)
    class Meta:
        db_table = "training_course"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("programme","key"), name="learn_train_track_unique"),
            models.CheckConstraint(condition=Q(revision__gte=1), name="learn_train_track_rev"),
            models.CheckConstraint(condition=~Q(key="") & Q(kind__in=("course","assessment")), name="learn_course_kind")]





class VersionQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if self.filter(published_at__isnull=False).exists() and (set(kwargs)-{"status","updated_at"} or kwargs.get("status", "retired") != "retired"):
            raise TrainingError("published_course_immutable",409)
        return super().update(**kwargs)
    def delete(self):
        if self.filter(published_at__isnull=False).exists(): raise TrainingError("published_course_immutable",409)
        return super().delete()


class CourseVersion(Scoped):
    course = models.ForeignKey(Course,on_delete=models.PROTECT,related_name="versions")
    version = models.CharField(max_length=64)
    title = models.CharField(max_length=200)
    summary = models.TextField()
    estimated_minutes = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=16,default="draft")
    content_digest = models.CharField(max_length=64,blank=True)
    required_step_count = models.PositiveSmallIntegerField(default=0)
    passing_score = models.PositiveSmallIntegerField(null=True,blank=True)
    published_at = models.DateTimeField(null=True,blank=True)
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL,null=True,blank=True,on_delete=models.PROTECT,related_name="published_learning_courses")
    revision = models.PositiveIntegerField(default=1)
    objects = VersionQuerySet.as_manager()
    def save(self,*args,**kwargs):
        old = type(self).objects.filter(pk=self.pk).first()
        if old and old.published_at is not None:
            fields = [field.attname for field in self._meta.fields if field.name not in {"status","updated_at"}]
            if any(getattr(old,name)!=getattr(self,name) for name in fields) or self.status not in {old.status,"retired"}:
                raise TrainingError("published_course_immutable",409)
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):
        if self.published_at is not None: raise TrainingError("published_course_immutable",409)
        return super().delete(*args,**kwargs)
    class Meta:
        db_table = "training_course_version"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("course","version"),name="learn_train_version_unique"),
            models.CheckConstraint(condition=~Q(version="") & Q(revision__gte=1),name="learn_train_version_valid"),
            models.CheckConstraint(condition=Q(status__in=("draft","published","retired")),name="learn_train_version_state"),
            models.CheckConstraint(condition=~Q(status="published") | (Q(published_at__isnull=False,required_step_count__gte=1)&~Q(content_digest="")),name="learn_train_publish_nonempty")]
        indexes = [models.Index(fields=("programme","status","course"),name="learn_train_version_lookup")]





class StepQuerySet(models.QuerySet):
    def update(self,**kwargs):
        if {"course_version","course_version_id"}&set(kwargs) or self.filter(course_version__published_at__isnull=False).exists():
            raise TrainingError("published_course_immutable",409)
        return super().update(**kwargs)
    def delete(self):
        if self.filter(course_version__published_at__isnull=False).exists():raise TrainingError("published_course_immutable",409)
        return super().delete()
    def bulk_create(self,objs,**kwargs):
        objs=list(objs)
        if CourseVersion.objects.filter(pk__in={obj.course_version_id for obj in objs},published_at__isnull=False).exists():
            raise TrainingError("published_course_immutable",409)
        return super().bulk_create(objs,**kwargs)


class CourseStep(models.Model):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    course_version = models.ForeignKey(CourseVersion,on_delete=models.PROTECT,related_name="steps")
    key = models.CharField(max_length=64)
    position = models.PositiveSmallIntegerField()
    title = models.CharField(max_length=200)
    body = models.TextField()
    required = models.BooleanField(default=True)
    questions = models.JSONField(default=list)
    grading = models.JSONField(default=dict)
    requires_acknowledgement = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    objects = StepQuerySet.as_manager()
    def save(self,*args,**kwargs):
        if CourseVersion.objects.filter(pk=self.course_version_id,published_at__isnull=False).exists():
            raise TrainingError("published_course_immutable",409)
        if type(self).objects.filter(pk=self.pk).filter(Q(course_version__published_at__isnull=False)|~Q(course_version_id=self.course_version_id)).exists():
            raise TrainingError("published_course_immutable",409)
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):
        if self.course_version.published_at is not None:raise TrainingError("published_course_immutable",409)
        return super().delete(*args,**kwargs)
    class Meta:
        db_table = "training_course_step"
        default_permissions = ()
        ordering = ("position",)
        constraints = [models.UniqueConstraint(fields=("course_version","key"),name="learn_train_step_key_unique"),
            models.UniqueConstraint(fields=("course_version","position"),name="learn_train_step_pos_unique"),
            models.CheckConstraint(condition=~Q(key="") & Q(position__gte=1),name="learn_train_step_valid")]





class AssessmentAttempt(Scoped,AppendOnly):
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="learning_assessment_attempts")
    course_version = models.ForeignKey(CourseVersion,on_delete=models.PROTECT,related_name="assessment_attempts")
    total = models.PositiveSmallIntegerField()
    required_score = models.PositiveSmallIntegerField()
    responses = models.JSONField(default=dict)
    score = models.PositiveSmallIntegerField()
    passed = models.BooleanField()
    passed_at = models.DateTimeField(null=True,blank=True)
    idempotency_key = models.CharField(max_length=128)
    request_digest = models.CharField(max_length=64)
    class Meta:
        db_table = "training_assessment_attempt"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("programme","user","course_version","idempotency_key"),name="learn_ethics_attempt_unique"),
            models.CheckConstraint(condition=Q(total__gte=1,required_score__gte=1,required_score__lte=models.F("total"),score__lte=models.F("total")),name="learn_assessment_score"),
            models.CheckConstraint(condition=Q(passed=True,score__gte=models.F("required_score"),passed_at__isnull=False)|Q(passed=False,score__lt=models.F("required_score"),passed_at__isnull=True),name="learn_assessment_pass"),
            models.CheckConstraint(condition=~Q(idempotency_key="")&~Q(request_digest=""),name="learn_ethics_key_valid")]
        indexes = [models.Index(fields=("programme","user","course_version","passed"),name="learn_ethics_pass_lookup")]





class Enrollment(Scoped):
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="learning_training_enrollments")
    course_version = models.ForeignKey(CourseVersion,on_delete=models.PROTECT,related_name="enrollments")
    status = models.CharField(max_length=16,default="active")
    revision = models.PositiveIntegerField(default=1)
    started_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True,blank=True)
    class Meta:
        db_table = "training_enrollment"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("programme","user","course_version"),name="learn_enrollment_unique"),
            models.CheckConstraint(condition=Q(revision__gte=1,status__in=("active","completed")),name="learn_enrollment_valid"),
            models.CheckConstraint(condition=~Q(status="completed")|Q(completed_at__isnull=False),name="learn_enrollment_done_valid")]
        indexes = [models.Index(fields=("programme","user","status"),name="learn_enrollment_lookup")]





class StepProgress(models.Model):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    enrollment = models.ForeignKey(Enrollment,on_delete=models.PROTECT,related_name="progress")
    step = models.ForeignKey(CourseStep,on_delete=models.PROTECT,related_name="progress")
    responses = models.JSONField(default=dict)
    accepted = models.BooleanField(default=False)
    feedback = models.JSONField(default=list)
    completed_at = models.DateTimeField(null=True,blank=True)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        db_table = "training_step_progress"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("enrollment","step"),name="learn_step_progress_unique"),
            models.CheckConstraint(condition=Q(revision__gte=1),name="learn_step_progress_rev"),
            models.CheckConstraint(condition=Q(accepted=False)|Q(completed_at__isnull=False),name="learn_step_accepted_valid")]





class MutationReceipt(AppendOnly):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    programme = models.ForeignKey("Programme", on_delete=models.PROTECT)
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="learning_training_receipts")
    operation = models.CharField(max_length=40)
    scope = models.CharField(max_length=200)
    idempotency_key = models.CharField(max_length=128)
    request_digest = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        db_table = "training_mutation_receipt"
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("programme","user","operation","scope","idempotency_key"),name="learn_training_receipt_unique"),
            models.CheckConstraint(condition=~Q(operation="")&~Q(scope="")&~Q(idempotency_key="")&~Q(request_digest=""),name="learn_training_receipt_valid")]
        indexes = [models.Index(fields=("programme","user","created_at"),name="learn_training_receipt_lookup")]





class Certification(Scoped):
    user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="learning_certifications")
    enrollment = models.OneToOneField(Enrollment,on_delete=models.PROTECT,related_name="certification")
    course = models.ForeignKey(Course,on_delete=models.PROTECT,related_name="certifications")
    course_version = models.ForeignKey(CourseVersion,on_delete=models.PROTECT,related_name="certifications")
    issued_at = models.DateTimeField()
    status = models.CharField(max_length=16,default="active")
    expires_at = models.DateTimeField(null=True,blank=True)
    revoked_at = models.DateTimeField(null=True,blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="revoked_learning_certifications")
    revoke_reason = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=1)
    class Meta:
        db_table = "training_certification"
        default_permissions = ()
        constraints = [models.CheckConstraint(condition=Q(status__in=("active","revoked"),revision__gte=1),name="learn_certificate_valid"),
            models.CheckConstraint(condition=~Q(status="revoked")|(Q(revoked_at__isnull=False,revoked_by__isnull=False)&~Q(revoke_reason="")),name="learn_certificate_revoke_valid")]
        indexes = [models.Index(fields=("programme","course","status","user"),name="learn_certificate_roster_idx")]





class AuditEntry(AppendOnly):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    programme = models.ForeignKey("Programme", on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="learning_training_audits")
    subject_user = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="learning_training_audits_received")
    action = models.CharField(max_length=40)
    resource_type = models.CharField(max_length=40)
    resource_id = models.UUIDField()
    from_revision = models.PositiveIntegerField(null=True,blank=True)
    to_revision = models.PositiveIntegerField(null=True,blank=True)
    reason = models.TextField(blank=True)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        db_table = "training_audit"
        default_permissions = ()
        constraints = [models.CheckConstraint(condition=~Q(action="")&~Q(resource_type=""),name="learn_training_audit_valid")]
        indexes = [models.Index(fields=("programme","resource_type","resource_id","created_at"),name="learn_training_audit_resource"),
            models.Index(fields=("programme","subject_user","created_at"),name="learn_training_audit_member")]





class CoursePrerequisite(Scoped):
    objects=StepQuerySet.as_manager()
    course_version=models.ForeignKey(CourseVersion,on_delete=models.PROTECT,related_name="prerequisites")
    required_version=models.ForeignKey(CourseVersion,on_delete=models.PROTECT,related_name="required_by")
    class Meta:
        db_table="training_course_prerequisite"
        default_permissions=()
        constraints=[models.UniqueConstraint(fields=("course_version","required_version"),name="learn_prerequisite_unique"),
            models.CheckConstraint(condition=~Q(course_version=models.F("required_version")),name="learn_prerequisite_not_self")]
    def save(self,*args,**kwargs):
        if type(self).objects.filter(pk=self.pk).filter(Q(course_version__published_at__isnull=False)|~Q(course_version_id=self.course_version_id)).exists():raise TrainingError("published_course_immutable",409)
        if self.course_version.published_at is not None:raise TrainingError("published_course_immutable",409)
        if self.programme_id!=self.course_version.programme_id or self.programme_id!=self.required_version.programme_id:
            raise TrainingError("programme_mismatch",409)
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):
        if self.course_version.published_at is not None:raise TrainingError("published_course_immutable",409)
        return super().delete(*args,**kwargs)


class EnrollmentPrerequisite(AppendOnly):
    id=models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    enrollment=models.ForeignKey(Enrollment,on_delete=models.PROTECT,related_name="prerequisite_results")
    prerequisite=models.ForeignKey(CoursePrerequisite,on_delete=models.PROTECT,related_name="enrollment_results")
    attempt=models.ForeignKey(AssessmentAttempt,on_delete=models.PROTECT,related_name="prerequisite_results")
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        db_table="training_enrollment_prereq"
        default_permissions=()
        constraints=[models.UniqueConstraint(fields=("enrollment","prerequisite"),name="learn_enroll_prereq_unique")]
