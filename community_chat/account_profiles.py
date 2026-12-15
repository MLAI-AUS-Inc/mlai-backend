"""Versioned updates to the public fields of a member's canonical account."""

import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, ValidationError

from .models import AccountDeletionRequest, CommunityChatAccountSession, CommunityChatDevice, DeviceBindingStatus
from .serializers import profile_version_for_user


def public_profile_devices():
    """Verified profile identities that are still visible after account or Chat deletion."""
    deletion = AccountDeletionRequest.objects.filter(user_id=OuterRef("user_id")).filter(
        ~Q(status=AccountDeletionRequest.Status.COMPLETED)
        | Q(completed_at__gte=OuterRef("verified_at")),
    )
    return CommunityChatDevice.objects.filter(
        status__in=(DeviceBindingStatus.VERIFIED, DeviceBindingStatus.REVOKED),
        verified_at__isnull=False,
        user__is_active=True,
    ).filter(~Exists(deletion))


def auto_plus_enabled():
    """Whether Auto+ badge capture is on (``COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED``, default off)."""
    from django.conf import settings

    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED", False))


class ProfileVersionConflict(ValueError):
    """The account changed after the client last read its profile."""


def update_account_profile(*, authenticated_session, values):
    """Update only public profile fields under the account/session lock order.

    Recheck session authority after acquiring the locks so revocation, account
    deactivation and credential rotation cannot race a queued profile write.
    The caller must validate ``values`` with the profile update serializer.
    """
    with transaction.atomic():
        user_model = get_user_model()
        user = user_model.objects.select_for_update().get(
            pk=authenticated_session.user_id,
        )
        session = (
            CommunityChatAccountSession.objects.select_for_update()
            .filter(pk=authenticated_session.pk, user=user)
            .first()
        )
        now = timezone.now()
        if (
            session is None
            or not user.is_active
            or session.revoked_at is not None
            or session.auth_version != user.auth_version
            or session.access_expires_at <= now
            or session.expires_at <= now
            or not secrets.compare_digest(
                session.access_token_hash,
                authenticated_session.access_token_hash,
            )
        ):
            raise AuthenticationFailed("MLAI Chat session has expired.")
        if values["profile_version"] != profile_version_for_user(user):
            raise ProfileVersionConflict()

        if avatar := values.get("avatar_url"):
            from .roo_avatar.portraits import PREFIX
            from .roo_avatar.services import current_portrait

            if avatar.startswith(PREFIX) and avatar != current_portrait(user):
                raise ValidationError({"avatar_url": "Reload your saved Roo outfit and try again."})
        changes = {}
        if "display_name" in values:
            from .onboarding import name_review_reasons
            if name_review_reasons(values["display_name"]):
                raise ValidationError({"display_name": "This name needs committee review. Contact hi@mlai.au for help."})
            user.full_name = values["display_name"]
            changes.update(first_name=user.first_name, last_name=user.last_name)
        for field in ("about", "avatar_url"):
            if field in values:
                changes[field] = values[field]
        photo_chosen = (
            "avatar_url" in values
            and auto_plus_enabled()
            and (values["avatar_url"] or None) != (user.avatar_url or None)
        )

        previous_timestamp = user.updated_at or user.date_joined
        changes["updated_at"] = (
            max(
                now,
                previous_timestamp + timedelta(microseconds=1),
            )
            if previous_timestamp
            else now
        )
        # Updating explicit fields also keeps the version monotonic when the
        # wall clock moves backwards. Model.save(auto_now) would replace it.
        user_model.objects.filter(pk=user.pk).update(**changes)
        if photo_chosen:
            # The member chose this photo themself (Slack copies never pass here).
            from .volunteer.models import MemberPhotoChoice

            if values["avatar_url"]:
                MemberPhotoChoice.objects.update_or_create(user=user, defaults={"chosen_at": now})
            else:
                MemberPhotoChoice.objects.filter(user=user).delete()
        for field, value in changes.items():
            setattr(user, field, value)
        return user
