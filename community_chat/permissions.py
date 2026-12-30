"""Account authority for Chat, independent of other MLAI admin products."""

from .models import ChatRole, CommunityChatDevice, DeviceBindingStatus, Moderator


def is_chat_admin(role):
    """Both administration tiers can manage ordinary Chat members."""
    return role in ("owner", "admin")


def can_delete_channel_messages(user):
    """A deletion-only grant. Device and channel access are separate checks."""
    from roo.models import PointsAdmin
    from roo.permissions import MLAI_ADMIN_ROLES

    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    return is_chat_admin(appointed_chat_role(user)) or PointsAdmin.objects.filter(
        user=user, is_active=True, role__in=MLAI_ADMIN_ROLES,
    ).exists()


def appointed_chat_role(user):
    """Read appointments even for inactive targets, whose access stays protected."""
    return ChatRole.objects.filter(user=user).values_list("role", flat=True).first()


def chat_role(user):
    """Return the current Chat role of an active authenticated MLAI account."""
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return "member"
    appointment = appointed_chat_role(user)
    if appointment:
        return appointment
    if Moderator.objects.filter(user=user, is_active=True).exists():
        return "moderator"
    return "member"


def verified_device_user(public_key):
    """Return the active account behind a live, verified device key, or None."""
    device = (
        CommunityChatDevice.objects.select_related("user")
        .filter(
            public_key=public_key,
            status=DeviceBindingStatus.VERIFIED,
            revoked_at__isnull=True,
            user__is_active=True,
        )
        .first()
    )
    return device.user if device else None


def device_chat_role(public_key):
    """Resolve authority only through a live, verified device/account binding."""
    user = verified_device_user(public_key)
    return chat_role(user) if user else "member"


def device_protection_role(public_key):
    """Keep administrator targets protected after device/account revocation.

    This role only denies peer changes; it must never authorize an actor. A
    current binding takes precedence over historical ownership of a reused key.
    """
    devices = CommunityChatDevice.objects.filter(public_key=public_key)
    device = (
        devices.filter(
            status__in=(DeviceBindingStatus.PENDING, DeviceBindingStatus.VERIFIED),
            revoked_at__isnull=True,
        ).first()
        or devices.order_by("-created_at").first()
    )
    if device is None:
        return "member"
    return appointed_chat_role(device.user) or "member"


def has_verified_installation(user, public_key, installation_id):
    """Whether the session runs on the account's own verified, unrevoked installation."""
    return bool(installation_id) and CommunityChatDevice.objects.filter(
        user=user,
        public_key=public_key,
        installation_id=installation_id,
        status=DeviceBindingStatus.VERIFIED,
        revoked_at__isnull=True,
    ).exists()


def account_chat_role(user, public_key, installation_id):
    """A session may use only its own account's verified device installation."""
    if not has_verified_installation(user, public_key, installation_id):
        return "member"
    return chat_role(user)


def role_capabilities(role):
    """Expose the same small permission matrix to mobile and desktop clients."""
    return {
        "role": role,
        "can_create_channels": role in ("owner", "admin", "moderator"),
        "can_mention_channel": True,  # Slack default; relay enforces channel-specific restrictions.
        "can_manage_channels": is_chat_admin(role),
        "can_manage_members": is_chat_admin(role),
        "can_moderate": is_chat_admin(role),
        "can_manage_admins": role == "owner",
    }
