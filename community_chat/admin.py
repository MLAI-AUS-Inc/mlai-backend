from django.contrib import admin
from community_chat.admin_authority import MemberAudienceAuthorityAdminMixin
from . import onboarding_admin  # noqa: F401 -- register the private review queue

from .models import (
    ChatRole,
    AccountDeletionRequest,
    AccountDeletionTask,
    AiConsentRecord,
    Moderator,
    CommunityChatBootstrapToken,
    CommunityChatAccountSession,
    CommunityChatChallenge,
    CommunityChatDevice,
    CommunityChatDeviceAuthRequest,
    CommunityChatEmailCodeChallenge,
    CommunityChatEmailCodeDelivery,
    CommunityChatInviteAudit,
)


@admin.register(ChatRole)
class ChatRoleAdmin(admin.ModelAdmin):
    """Inspect appointments; changes use the authenticated Chat owner controls."""

    list_display = ("user", "role", "created_at", "updated_at")
    search_fields = ("user__email",)
    readonly_fields = ("user", "role", "created_at", "updated_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AccountDeletionRequest)
class AccountDeletionRequestAdmin(admin.ModelAdmin):
    """Operational queue; completion must be performed by verified cleanup code."""

    list_display = ("id", "user_id", "scope", "status", "requested_at", "completed_at")
    list_filter = ("status", "scope")
    ordering = ("requested_at",)
    readonly_fields = tuple(field.name for field in AccountDeletionRequest._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AccountDeletionTask)
class AccountDeletionTaskAdmin(admin.ModelAdmin):
    """Inspect incomplete cleanup; operators cannot manufacture completion."""

    list_display = ("id", "request_id", "target", "status", "attempts", "next_attempt_at", "error_code")
    list_filter = ("status", "target")
    readonly_fields = tuple(field.name for field in AccountDeletionTask._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AiConsentRecord)
class AiConsentRecordAdmin(admin.ModelAdmin):
    """Staff can inspect consent but cannot grant it on a member's behalf."""

    list_display = ("user_id", "purpose", "disclosure_version", "granted_at", "withdrawn_at")
    readonly_fields = tuple(field.name for field in AiConsentRecord._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Moderator)
class ModeratorAdmin(admin.ModelAdmin):
    list_display = ("user", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("user__email",)
    autocomplete_fields = ("user",)
    readonly_fields = ("created_at", "updated_at")


@admin.register(CommunityChatDevice)
class CommunityChatDeviceAdmin(MemberAudienceAuthorityAdminMixin, admin.ModelAdmin):
    list_display = ("user_id", "name", "platform", "public_key_prefix", "status", "verified_at", "revoked_at")
    list_filter = ("status", "client_id", "platform")
    search_fields = ("user__email", "public_key", "installation_id", "name")
    readonly_fields = (
        "id",
        "user", "public_key", "status",
        "created_at",
        "updated_at",
        "verified_at",
        "last_verified_membership_at",
        "last_seen_at",
        "revoked_at",
    )

    def has_add_permission(self, request):
        """Verified devices are enrolled through the account's relay flow."""
        return False

    @admin.display(description="Public key")
    def public_key_prefix(self, obj):
        return obj.public_key[:16]


@admin.register(CommunityChatChallenge)
class CommunityChatChallengeAdmin(admin.ModelAdmin):
    list_display = ("id", "user_id", "public_key_prefix", "origin", "expires_at", "used_at")
    readonly_fields = tuple(field.name for field in CommunityChatChallenge._meta.fields)

    @admin.display(description="Public key")
    def public_key_prefix(self, obj):
        return obj.public_key[:16]


@admin.register(CommunityChatInviteAudit)
class CommunityChatInviteAuditAdmin(admin.ModelAdmin):
    list_display = ("id", "device_id", "adapter_invite_id", "issued_at", "confirmed_at")
    readonly_fields = tuple(field.name for field in CommunityChatInviteAudit._meta.fields)


@admin.register(CommunityChatDeviceAuthRequest)
class CommunityChatDeviceAuthRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "public_key", "user_id", "origin", "expires_at", "consumed_at")
    readonly_fields = tuple(field.name for field in CommunityChatDeviceAuthRequest._meta.fields)


@admin.register(CommunityChatBootstrapToken)
class CommunityChatBootstrapTokenAdmin(admin.ModelAdmin):
    list_display = ("id", "user_id", "public_key", "expires_at", "revoked_at")
    readonly_fields = tuple(field.name for field in CommunityChatBootstrapToken._meta.fields)


@admin.register(CommunityChatEmailCodeChallenge)
class CommunityChatEmailCodeChallengeAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user_id",
        "client_id",
        "platform",
        "attempt_count",
        "expires_at",
        "consumed_at",
        "invalidated_at",
    )
    list_filter = ("client_id", "platform")
    readonly_fields = tuple(field.name for field in CommunityChatEmailCodeChallenge._meta.fields)


@admin.register(CommunityChatEmailCodeDelivery)
class CommunityChatEmailCodeDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "challenge_id",
        "status",
        "attempts",
        "available_at",
        "sent_at",
    )
    list_filter = ("status",)
    readonly_fields = tuple(field.name for field in CommunityChatEmailCodeDelivery._meta.fields)


@admin.register(CommunityChatAccountSession)
class CommunityChatAccountSessionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user_id",
        "client_id",
        "platform",
        "installation_id",
        "access_expires_at",
        "expires_at",
        "revoked_at",
    )
    list_filter = ("client_id", "platform")
    search_fields = ("user__email", "installation_id", "name")
    readonly_fields = tuple(field.name for field in CommunityChatAccountSession._meta.fields)


from .desktop_install_models import DesktopInstall  # noqa: E402
from .desktop_installs import ACTIVE_WINDOW, active_build_summary  # noqa: E402


@admin.register(DesktopInstall)
class DesktopInstallAdmin(admin.ModelAdmin):
    """Desktop builds in use; the summary counts members active in 30 days."""

    change_list_template = "admin/community_chat/desktopinstall/change_list.html"
    list_display = ("user", "os", "arch", "app_version", "last_seen_at", "first_seen_at")
    list_filter = ("os", "arch", "app_version")
    date_hierarchy = "last_seen_at"
    ordering = ("-last_seen_at",)
    search_fields = ("user__email",)
    readonly_fields = tuple(field.name for field in DesktopInstall._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        extra_context = {
            **(extra_context or {}),
            "active_builds": active_build_summary(),
            "active_window_days": ACTIVE_WINDOW.days,
        }
        return super().changelist_view(request, extra_context=extra_context)


from .channel_section_models import ChannelSectionOverride  # noqa: E402


@admin.register(ChannelSectionOverride)
class ChannelSectionOverrideAdmin(admin.ModelAdmin):
    """Channels a Chat admin moved to another sidebar section for everyone."""

    list_display = ("channel_key", "section", "moved_by", "updated_at")
    list_filter = ("section",)
    search_fields = ("channel_key",)
    raw_id_fields = ("moved_by",)
