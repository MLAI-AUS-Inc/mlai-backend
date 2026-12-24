"""Owner-bound Socials connections. The provider retains all platform credentials."""

from django.conf import settings
from django.db import models


class PersonalSocialProfile(models.Model):
    """One private scheduler profile per MLAI account, independent of its current role."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    provider_id = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)


class PersonalSocialAccount(models.Model):
    """One pending or verified personal identity per profile and supported network."""

    profile = models.ForeignKey(PersonalSocialProfile, related_name="accounts", on_delete=models.CASCADE)
    platform = models.CharField(max_length=16)
    connection_id = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    account_id = models.CharField(max_length=100, unique=True, null=True)
    platform_user_id = models.CharField(max_length=255, null=True)
    username = models.CharField(max_length=255, null=True)
    verified_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["profile", "platform"], name="social_profile_network"),
            models.UniqueConstraint(fields=["platform", "platform_user_id"], name="social_identity_owner"),
            models.CheckConstraint(
                condition=(
                    models.Q(verified_at__isnull=True, account_id__isnull=True,
                             platform_user_id__isnull=True, username__isnull=True)
                    | models.Q(verified_at__isnull=False, account_id__isnull=False,
                               platform_user_id__isnull=False, username__isnull=False)
                ),
                name="social_identity_verified",
            ),
        ]
