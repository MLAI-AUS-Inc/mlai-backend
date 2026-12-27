from django.contrib import admin

from .models import (
    GmailAttachmentArtifact,
    GmailMessageArtifact,
    GmailSyncCursor,
    GmailThreadArtifact,
    LinearIssueArtifact,
    LinearProjectArtifact,
    LinearProjectSelection,
    LinearProjectUpdateArtifact,
    MonthlyUpdateDraft,
    MonthlyUpdateReminderDelivery,
    MonthlyUpdateReminderStatus,
    SlackChannelSelection,
    SlackMessageArtifact,
    SlackThreadArtifact,
    StartupDataDeletionRequest,
    StartupEvent,
    StartupManualDocument,
    StartupMetricObservation,
    StartupProfile,
    UserStartupBinding,
)


@admin.register(StartupProfile)
class StartupProfileAdmin(admin.ModelAdmin):
    list_display = ("organization", "default_currency", "stage", "updated_at")
    search_fields = ("organization__name", "organization__domain", "stage")
    list_filter = ("default_currency", "updated_at")


@admin.register(UserStartupBinding)
class UserStartupBindingAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "organization",
        "google_connection",
        "role",
        "is_default_for_gmail",
        "coworking_discount_eligible",
        "updated_at",
    )
    search_fields = ("user__email", "organization__domain", "role")
    list_filter = ("is_default_for_gmail", "coworking_discount_eligible", "updated_at")


@admin.register(StartupManualDocument)
class StartupManualDocumentAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "company",
        "original_filename",
        "content_type",
        "file_size_bytes",
        "extraction_status",
        "created_by",
        "created_at",
    )
    search_fields = ("organization__domain", "company__name", "original_filename", "created_by__email")
    list_filter = ("extraction_status", "content_type", "created_at")
    readonly_fields = ("storage_path", "parse_notes", "last_error", "metadata")


@admin.register(GmailSyncCursor)
class GmailSyncCursorAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "google_connection",
        "last_history_id",
        "last_message_internal_date",
        "backfill_completed_at",
    )
    search_fields = ("organization__domain", "google_connection__google_email", "last_history_id")
    list_filter = ("backfill_completed_at", "updated_at")


@admin.register(GmailMessageArtifact)
class GmailMessageArtifactAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "gmail_message_id",
        "gmail_thread_id",
        "internal_date",
        "relevance_label",
        "heuristic_score",
    )
    search_fields = ("organization__domain", "gmail_message_id", "gmail_thread_id", "subject", "from_address")
    list_filter = ("relevance_label", "has_attachments", "internal_date")


@admin.register(GmailThreadArtifact)
class GmailThreadArtifactAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "gmail_thread_id",
        "source_message_count",
        "hydration_status",
        "extraction_status",
        "updated_at",
    )
    search_fields = ("organization__domain", "gmail_thread_id")
    list_filter = ("hydration_status", "extraction_status")


@admin.register(GmailAttachmentArtifact)
class GmailAttachmentArtifactAdmin(admin.ModelAdmin):
    list_display = ("organization", "filename", "mime_type", "size_bytes", "extraction_status", "updated_at")
    search_fields = ("organization__domain", "filename", "mime_type", "gmail_attachment_id")
    list_filter = ("extraction_status", "mime_type")
    readonly_fields = ("last_error",)


@admin.register(SlackChannelSelection)
class SlackChannelSelectionAdmin(admin.ModelAdmin):
    list_display = ("organization", "connection", "channel_name", "channel_id", "selected", "last_synced_at")
    search_fields = ("organization__domain", "channel_name", "channel_id", "connection__account_label")
    list_filter = ("selected", "is_private", "last_synced_at", "updated_at")


@admin.register(SlackMessageArtifact)
class SlackMessageArtifactAdmin(admin.ModelAdmin):
    list_display = ("organization", "channel_name", "slack_message_ts", "author_name", "posted_at")
    search_fields = ("organization__domain", "channel_name", "channel_id", "slack_message_ts", "author_name", "text")
    list_filter = ("channel_name", "posted_at")


@admin.register(SlackThreadArtifact)
class SlackThreadArtifactAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "channel_name",
        "thread_ts",
        "source_message_count",
        "relevance_label",
        "heuristic_score",
        "relevance_score",
        "extraction_status",
        "latest_message_at",
    )
    search_fields = ("organization__domain", "channel_name", "channel_id", "thread_ts", "cleaned_text")
    list_filter = ("relevance_label", "needs_extraction", "extraction_status", "channel_name", "latest_message_at")


@admin.register(LinearProjectSelection)
class LinearProjectSelectionAdmin(admin.ModelAdmin):
    list_display = ("organization", "connection", "project_name", "linear_project_id", "selected", "last_synced_at")
    search_fields = ("organization__domain", "project_name", "linear_project_id", "connection__account_label")
    list_filter = ("selected", "project_status", "project_health", "last_synced_at", "updated_at")


@admin.register(LinearProjectArtifact)
class LinearProjectArtifactAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "name",
        "status_name",
        "health",
        "relevance_label",
        "relevance_score",
        "extraction_status",
        "target_date",
    )
    search_fields = ("organization__domain", "name", "linear_project_id", "description")
    list_filter = ("status_type", "health", "relevance_label", "needs_extraction", "extraction_status")


@admin.register(LinearIssueArtifact)
class LinearIssueArtifactAdmin(admin.ModelAdmin):
    list_display = ("organization", "identifier", "title", "state_name", "priority_label", "updated_at_linear")
    search_fields = ("organization__domain", "identifier", "linear_issue_id", "title", "description")
    list_filter = ("state_type", "priority_label", "team_name", "updated_at_linear")


@admin.register(LinearProjectUpdateArtifact)
class LinearProjectUpdateArtifactAdmin(admin.ModelAdmin):
    list_display = ("organization", "project", "health", "author_name", "updated_at_linear")
    search_fields = ("organization__domain", "linear_project_update_id", "body", "author_name")
    list_filter = ("health", "updated_at_linear")


@admin.register(StartupMetricObservation)
class StartupMetricObservationAdmin(admin.ModelAdmin):
    list_display = ("organization", "metric_key", "source_provider", "period_month", "value_text", "confidence", "updated_at")
    search_fields = ("organization__domain", "metric_key", "metric_name", "value_text")
    list_filter = ("source_provider", "period_month")


@admin.register(StartupEvent)
class StartupEventAdmin(admin.ModelAdmin):
    list_display = ("organization", "canonical_key", "event_type", "month_bucket", "investor_importance", "needs_review")
    search_fields = ("organization__domain", "canonical_key", "title", "summary")
    list_filter = ("event_type", "month_bucket", "needs_review")


@admin.register(MonthlyUpdateDraft)
class MonthlyUpdateDraftAdmin(admin.ModelAdmin):
    list_display = ("organization", "month", "status", "groundedness_status", "model_name", "updated_at")
    search_fields = ("organization__domain", "title", "model_name")
    list_filter = ("status", "groundedness_status", "month")


class ReminderStatusFilter(admin.SimpleListFilter):
    title = "status"
    parameter_name = "status__exact"

    def lookups(self, request, model_admin):
        # The stored choice label predates local drafts held for staff review.
        return [
            (value, "Drafted" if value == MonthlyUpdateReminderStatus.DRAFTED else label)
            for value, label in MonthlyUpdateReminderStatus.choices
        ]

    def queryset(self, request, queryset):
        return queryset.filter(status=self.value()) if self.value() else queryset


@admin.register(MonthlyUpdateReminderDelivery)
class MonthlyUpdateReminderDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "reminder_kind",
        "reminder_date",
        "delivery_status",
        "recipient_email",
        "provider_id",
        "attempt_count",
        "dispatched_at",
    )
    search_fields = ("user__email", "recipient_email", "idempotency_key", "customerio_delivery_id")
    list_filter = ("reminder_kind", ReminderStatusFilter, "reminder_date")
    readonly_fields = (
        "user",
        "reminder_kind",
        "reminder_date",
        "delivery_status",
        "idempotency_key",
        "recipient_email",
        "template_id",
        "target_snapshot",
        "provider_id",
        "provider_response",
        "attempt_count",
        "last_error",
        "dispatched_at",
        "created_at",
        "updated_at",
    )
    fields = readonly_fields
    actions = ("send_held_reminders",)

    @admin.display(description="Status", ordering="status")
    def delivery_status(self, obj):
        if obj.status == MonthlyUpdateReminderStatus.DRAFTED and obj.provider_response.get("held_for_review"):
            return "Held for staff review"
        return obj.get_status_display()

    @admin.display(description="Provider delivery ID", ordering="customerio_delivery_id")
    def provider_id(self, obj):
        return obj.customerio_delivery_id

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_send_permission(self, request):
        """Releasing a held reminder sends real email, so it needs the model's
        change permission, even though this admin's forms stay read-only."""
        opts = self.opts
        return request.user.has_perm(f"{opts.app_label}.change_{opts.model_name}")

    @admin.action(description="Send held reminders (Resend)", permissions=["send"])
    def send_held_reminders(self, request, queryset):
        from django.core.exceptions import PermissionDenied

        from .monthly_update_reminders import release_held_reminder

        # Checked again here so a direct call or forged POST can't skip the filter.
        if not self.has_send_permission(request):
            raise PermissionDenied
        outcomes = [release_held_reminder(pk) for pk in queryset.values_list("pk", flat=True)]
        sent = sum(1 for outcome in outcomes if outcome.get("status") == "sent")
        skipped = sum(1 for outcome in outcomes if outcome.get("status") == "skipped")
        self.message_user(
            request,
            f"Sent {sent}; skipped {skipped} not held; {len(outcomes) - sent - skipped} failed or retrying.",
        )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StartupDataDeletionRequest)
class StartupDataDeletionRequestAdmin(admin.ModelAdmin):
    list_display = ("organization", "provider", "status", "delete_derived_data", "google_account", "completed_at")
    search_fields = ("organization__domain", "request_id", "google_account", "reason")
    list_filter = ("provider", "status", "delete_derived_data", "created_at")
    readonly_fields = ("request_id", "deleted_counts", "warnings", "metadata", "started_at", "completed_at")
