import uuid

from django.conf import settings
from django.db import models
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin, BaseUserManager
from django.db.models.functions import Lower
from django.utils import timezone


class CustomUserManager(BaseUserManager):
    def for_email(self, email):
        normalized = self.normalize_email(email)
        return self.filter(
            models.Q(email__iexact=normalized)
            | models.Q(pk__in=UserEmailAlias.objects.using(self.db).filter(
                email__iexact=normalized,
            ).values('user_id'))
        )

    def resolve_email(self, email):
        return self.for_email(email).first()

    def get_by_natural_key(self, username):
        # Django password login (including JWT/admin) must use the same identity.
        return self.for_email(username).get()

    def get_or_create_for_email(self, email, *, defaults=None):
        from django.db import transaction
        from .email_aliases import lock_email_namespace

        email = self.normalize_email(email)
        with transaction.atomic(using=self.db):
            lock_email_namespace(email, using=self.db)
            user = self.resolve_email(email)
            if user is not None:
                return user, False
            values = dict(defaults or {})
            values.pop('email', None)
            return self.create(email=email, **values), True

    @classmethod
    def normalize_email(cls, email):
        """Return the canonical account identifier used by every auth flow."""

        return super().normalize_email(str(email or "").strip()).lower()

    def create_user(self, email, role=None, password=None, **extra_fields):
        if not email:
            raise ValueError('Email is required.')
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.is_active = True
        user.save(using=self._db)
        return user

    def create_superuser(self, email, role=None, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        return self.create_user(email, role, password, **extra_fields)

class User(AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True)
    community_chat_profile_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    slack_id = models.CharField(max_length=50, blank=True, null=True, unique=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    
    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()
    
    @full_name.setter
    def full_name(self, value):
        parts = value.strip().split(' ', 1)
        self.first_name = parts[0]
        if len(parts) > 1:
            self.last_name = parts[1]
        else:
            self.last_name = ''
    phone = models.CharField(max_length=20, blank=True, null=True)
    about = models.TextField(blank=True, null=True)
    is_superuser = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)  # Required for admin interface
    date_joined = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    email_verified_at = models.DateTimeField(blank=True, null=True)
    password_set_at = models.DateTimeField(blank=True, null=True)
    auth_version = models.PositiveIntegerField(default=1)
    avatar_url = models.URLField(blank=True, null=True)
    personas = models.JSONField(default=list, blank=True)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    objects = CustomUserManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower('email'),
                name='core_user_email_ci_unique',
            ),
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_primary_email = instance.__dict__.get('email')
        return instance

    def save(self, *args, **kwargs):
        self.email = type(self).objects.normalize_email(self.email)
        from .account_bans import guard_account_save
        from .email_aliases import guard_primary_email
        from django.db import transaction

        # Ban and account updates share a user-first boundary, so an in-flight
        # magic link or Slack profile refresh cannot undo a completed ban.
        with transaction.atomic(using=kwargs.get('using')):
            current = None
            if self.pk:
                current = type(self).objects.select_for_update().filter(pk=self.pk).only('auth_version', 'email').first()
                if current:
                    self.auth_version = max(self.auth_version, current.auth_version)
            update_fields = kwargs.get('update_fields')
            using = kwargs.get('using') or self._state.db or 'default'
            if current is not None and current.email != self.email:
                loaded_email = getattr(self, '_loaded_primary_email', None)
                explicit_change = (
                    'email' in update_fields
                    if update_fields is not None
                    else loaded_email is not None and self.email != loaded_email
                )
                if explicit_change:
                    from django.core.exceptions import ValidationError

                    guard_primary_email(self, using=using)
                    if not current.email.endswith('@slack.placeholder.com'):
                        raise ValidationError('Use the verified email-change workflow.')
                else:
                    # A stale profile or integration save must not restore a former primary address.
                    self.email = current.email
                    if update_fields is None:
                        kwargs['update_fields'] = [
                            field.name for field in self._meta.concrete_fields
                            if not field.primary_key and field.name not in {'email', 'email_verified_at'}
                            and field.attname in self.__dict__
                        ]
            if current is None:
                guard_primary_email(self, using=using)
            guard_account_save(self)
            super().save(*args, **kwargs)
            self._loaded_primary_email = self.email

    def _get_session_auth_hash(self, secret=None):
        if self.auth_version == 1:
            return super()._get_session_auth_hash(secret)
        from django.utils.crypto import salted_hmac
        return salted_hmac(
            'core.User.session_auth_version',
            f'{self.password}:{self.auth_version}', secret=secret, algorithm='sha256',
        ).hexdigest()

    def set_password(self, raw_password):
        super().set_password(raw_password)
        self.password_set_at = timezone.now() if raw_password is not None else None

    def __str__(self):
        return self.email


class UserEmailAlias(models.Model):
    """Operator-approved alternate identifier; outbound mail uses user.email."""

    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name='email_aliases')
    email = models.EmailField(max_length=254)
    created_at = models.DateTimeField(default=timezone.now)
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(Lower('email'), name='core_user_email_alias_ci_unique')]

    def save(self, *args, **kwargs):
        from django.db import transaction
        from .email_aliases import guard_alias_email

        self.email = User.objects.normalize_email(self.email)
        using = kwargs.get('using') or self._state.db or 'default'
        with transaction.atomic(using=using):
            guard_alias_email(self, using=using)
            super().save(*args, **kwargs)

    def __str__(self):
        return self.email


class AccountBan(models.Model):
    """Retained account/email denial; lifting a ban never restores credentials."""

    user = models.OneToOneField(User, on_delete=models.PROTECT, related_name='account_ban')
    email = models.EmailField(unique=True)
    reason = models.TextField(blank=True)
    banned_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='issued_account_bans')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='lifted_account_bans')
    revocation_pending = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(Lower('email'), name='core_account_ban_email_ci_unique')]


class PasswordResetChallenge(models.Model):
    """One-use password setup/reset secret; only the secret hash is persisted."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='password_reset_challenges',
    )
    secret_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(blank=True, null=True)
    requested_ip_hash = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=('user', 'created_at'), name='password_reset_user_idx'),
            models.Index(fields=('expires_at',), name='password_reset_expiry_idx'),
        ]

    def __str__(self):
        return f"{self.user_id}:{self.id}"


class PasswordResetDeliveryStatus(models.TextChoices):
    PENDING = 'pending', 'Pending'
    SENDING = 'sending', 'Sending'
    SENT = 'sent', 'Sent'
    FAILED = 'failed', 'Failed'
    CANCELLED = 'cancelled', 'Cancelled'


class PasswordResetEmailDelivery(models.Model):
    """Durable outbox row containing an encrypted reset link."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    challenge = models.OneToOneField(
        PasswordResetChallenge,
        on_delete=models.CASCADE,
        related_name='email_delivery',
    )
    encrypted_reset_link = models.TextField()
    status = models.CharField(
        max_length=16,
        choices=PasswordResetDeliveryStatus.choices,
        default=PasswordResetDeliveryStatus.PENDING,
    )
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    claimed_at = models.DateTimeField(blank=True, null=True)
    sent_at = models.DateTimeField(blank=True, null=True)
    last_error_code = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('created_at',)
        indexes = [
            models.Index(
                fields=('status', 'available_at', 'created_at'),
                name='password_delivery_pending_idx',
            ),
        ]

    def __str__(self):
        return f"{self.challenge_id}:{self.status}"


class SlackFounderAccountLink(models.Model):
    """Verified association between Roo's Slack user and a Founder Tools user."""

    slack_user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="slack_founder_account_link",
    )
    founder_user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="founder_slack_account_link",
    )
    verified_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "core_slackfounderaccountlink"
        constraints = [
            models.CheckConstraint(
                check=~models.Q(slack_user=models.F("founder_user")),
                name="core_sfal_distinct_users",
            ),
        ]

    def __str__(self):
        return f"Slack user {self.slack_user_id} -> Founder user {self.founder_user_id}"


class SlackFounderLinkRequest(models.Model):
    """Single-use request proving possession of a Roo Slack identity."""

    slack_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="slack_founder_link_requests",
    )
    token_digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    consumed_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="consumed_slack_founder_link_requests",
    )
    invalidated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "core_slackfounderlinkrequest"
        indexes = [
            models.Index(
                fields=["slack_user", "expires_at"],
                name="core_sflr_user_exp_idx",
            ),
            models.Index(
                fields=["slack_user", "created_at"],
                name="core_sflr_user_created_idx",
            ),
            models.Index(
                fields=["created_at"],
                name="core_sflr_created_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(
                        consumed_at__isnull=True,
                        consumed_by_user__isnull=True,
                    )
                    | models.Q(
                        consumed_at__isnull=False,
                        consumed_by_user__isnull=False,
                    )
                ),
                name="core_sflr_consumed_actor",
            ),
        ]

    def __str__(self):
        return f"Slack founder link request {self.pk} for user {self.slack_user_id}"


class Hackathon(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(unique=True)
    description = models.TextField()
    start_date = models.DateField()
    end_date = models.DateField()
    bg_image_url = models.URLField(blank=True, null=True)
    submission_deadline = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Participants can't submit after this time. Leave blank for no deadline.",
    )
    pitch_schedule_published = models.BooleanField(
        default=False,
        help_text="When ticked, teams can see their pitch room, Zoom link and time.",
    )
    pitch_minutes = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Length of each pitch slot in minutes, set when the schedule is made.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    def submissions_closed(self, now=None):
        if self.submission_deadline is None:
            return False
        return (now or timezone.now()) >= self.submission_deadline

from django.core.cache import cache

class GlobalSettings(models.Model):
    is_obscured = models.BooleanField(default=True, help_text="If set to True, submission scores will be hidden from users.")

    class Meta:
        verbose_name = "Global Settings"
        verbose_name_plural = "Global Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super(GlobalSettings, self).save(*args, **kwargs)
        cache.set('global_settings', self)

    def delete(self, *args, **kwargs):
        pass

    @classmethod
    def load(cls):
        obj, created = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return "Global Settings"

# Compatibility imports for one release after the Content Factory app split.
# New code should import these models from organizations, workflow_runs, or content_factory.
from organizations.models import Organization
from workflow_runs.models import (
    ContentFactoryApprovalState,
    ContentFactoryRun,
    ContentFactoryRunStatus,
    ContentFactoryRunStep,
    ContentFactoryRunStepAttempt,
    ContentFactoryStepStatus,
)
from content_factory.models import (
    AISaturation,
    AutomationRun,
    AutomationRunStatus,
    ClusterMembership,
    ComponentMapping,
    ContentFactoryHealingPromotionState,
    ContentFactoryHealingRecord,
    ContentFactoryJob,
    GeneratedComponent,
    KeywordSource,
    KeywordStatus,
    KeywordTier,
    KeywordVelocity,
    NotificationChannel,
    NotificationChannelType,
    NotificationConsentState,
    NotificationDelivery,
    NotificationDeliveryStatus,
    OrganizationContentConfig,
    PAQuestion,
    ResearchAutomation,
    ResearchAutomationStatus,
    ResearchedKeyword,
    ScheduledDiscoveryDispatch,
    ScheduledDiscoveryDispatchState,
    SemanticCluster,
    TrendStatus,
    WebsiteDesignSnapshot,
    WrittenArticle,
)
