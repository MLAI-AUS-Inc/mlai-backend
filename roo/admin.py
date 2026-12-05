from django.contrib import admin, messages
from . import event_discount_admin  # noqa: F401 -- register protected event offer/receipt admin
from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.html import format_html
from .models import (
    CommitteePortfolioMembership, PointsAdmin, Minter, Task, Ledger, PointsAccount, PointsPurchase, BoostPostAdmission,
    TaskSubmission, CoworkingBooking, CoworkingDayCapacity,
    MeetingRoom, MeetingRoomBlock, MeetingRoomBooking,
    RewardsCatalog, RewardRedemption, TaskTemplate, QuestProgress,
)


TEAM_ERROR_TEXT = {
    "not_allowed": "Only a superuser or an MLAI admin can change points admins.",
    "not_found": "it was already in that state",
    "superuser_managed": "they are a superuser, managed in Django",
    "self_change": "you can't change your own access",
    "last_admin": "they are the last admin and no active superuser exists",
    "already_active": "the same account already has another active row",
}


class CommitteePortfolioMembershipInline(admin.TabularInline):
    """Team history, read-only. Memberships are ended, never deleted."""

    model = CommitteePortfolioMembership
    fk_name = 'points_admin'
    extra = 0
    can_delete = False
    fields = ('portfolio', 'is_lead', 'created_at', 'added_by', 'ended_at', 'ended_by')
    readonly_fields = fields
    verbose_name = 'Team membership'
    verbose_name_plural = "Team memberships (history; change teams in MLAI Chat: Admin, Users and teams)"

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('added_by', 'ended_by').order_by('-ended_at', 'portfolio')

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PointsAdmin)
class PointsAdminAdmin(admin.ModelAdmin):
    list_display = ('admin_name', 'slack_user_id', 'role', 'portfolio', 'is_active', 'created_at')
    list_display_links = ('admin_name',)
    list_select_related = ('user',)
    list_filter = ('role', 'portfolio', 'is_active')
    search_fields = ('slack_user_id', 'user__email', 'user__first_name', 'user__last_name')
    # The primary portfolio must stay one of the person's active portfolio
    # memberships, so it is edited in MLAI Chat's Users and teams, not here.
    readonly_fields = ('created_at', 'portfolio')
    raw_id_fields = ('user',)
    inlines = (CommitteePortfolioMembershipInline,)
    actions = ('remove_points_admins', 'reactivate_points_admins')

    def admin_name(self, obj):
        if obj.user:
            return obj.user.full_name or obj.user.email
        return obj.slack_user_id
    admin_name.short_description = 'Admin Name'
    admin_name.admin_order_field = 'user__first_name'

    # Rows are deactivated, never deleted: their team memberships are
    # protected audit history (CommitteePortfolioMembership.points_admin is
    # PROTECT). "Remove" does what MLAI Chat's Users and teams does.
    def has_delete_permission(self, request, obj=None):
        return False

    def _run(self, request, queryset, call, verb):
        from community_chat import admin_team

        done, refused = [], []
        for row in queryset.select_related('user'):
            try:
                call(request.user, row.pk, from_django_admin=True)
            except admin_team.TeamError as error:
                refused.append(f"{row}: {TEAM_ERROR_TEXT.get(error.code, error.code)}")
            else:
                done.append(str(row))
        if done:
            self.message_user(request, f"{verb} {len(done)}: " + "; ".join(done), messages.SUCCESS)
        if refused:
            self.message_user(request, "Not changed: " + "; ".join(refused), messages.WARNING)

    @admin.action(description="Remove selected from admin (keeps history, ends their teams)",
                  permissions=('change',))
    def remove_points_admins(self, request, queryset):
        from community_chat import admin_team

        self._run(request, queryset.filter(is_active=True), admin_team.remove, "Removed")
        skipped = queryset.filter(is_active=False).count()
        if skipped:
            self.message_user(request, f"{skipped} already inactive, left as they were.", messages.INFO)

    @admin.action(description="Reactivate selected (old role, no teams)", permissions=('change',))
    def reactivate_points_admins(self, request, queryset):
        from community_chat import admin_team

        self._run(request, queryset.filter(is_active=False), admin_team.reactivate, "Reactivated")
        skipped = queryset.filter(is_active=True).count()
        if skipped:
            self.message_user(request, f"{skipped} already active, left as they were.", messages.INFO)

    def save_model(self, request, obj, form, change):
        """Unticking or ticking "Is active" goes through the same path as the actions."""

        from community_chat import admin_team

        if not (change and 'is_active' in form.changed_data):
            return super().save_model(request, obj, form, change)
        turning_on = obj.is_active
        obj.is_active = not turning_on  # save the other edits first, unchanged activity
        super().save_model(request, obj, form, change)
        call = admin_team.reactivate if turning_on else admin_team.remove
        try:
            call(request.user, obj.pk, from_django_admin=True)
        except admin_team.TeamError as error:
            self.message_user(
                request, f"Active status not changed: {TEAM_ERROR_TEXT.get(error.code, error.code)}.",
                messages.WARNING,
            )
        obj.refresh_from_db()


@admin.register(PointsAccount)
class PointsAccountAdmin(admin.ModelAdmin):
    list_display = (
        'user',
        'balance',
        'earned_balance',
        'purchased_topup_balance',
        'lifetime_earned',
        'lifetime_purchased_topup',
        'lifetime_spent',
        'updated_at',
    )
    list_filter = ('updated_at',)
    search_fields = ('user__email', 'user__slack_id')
    # Balances are projections of the append-only ledger.  Editing either the
    # legacy whole-Roo fields or the precision microroo fields here can make
    # the two projections disagree and bypass PointsService locking and
    # idempotency.  Operational adjustments must go through a service-backed
    # admin action (or a management command), never a ModelForm save.
    readonly_fields = (
        'user',
        'balance',
        'earned_balance',
        'purchased_topup_balance',
        'lifetime_earned',
        'lifetime_purchased_topup',
        'lifetime_spent',
        'expired_or_reversed_points',
        'balance_microroo',
        'earned_balance_microroo',
        'purchased_topup_balance_microroo',
        'lifetime_earned_microroo',
        'lifetime_purchased_topup_microroo',
        'lifetime_spent_microroo',
        'expired_or_reversed_microroo',
        'microroo_initialized',
        'digital_balance_microroo',
        'digital_refund_debt_microroo',
        'created_at',
        'updated_at',
    )
    ordering = ('-balance',)


@admin.register(PointsPurchase)
class PointsPurchaseAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'user',
        'slack_user_id',
        'pack_id',
        'checkout_request_id',
        'points_amount',
        'amount_cents',
        'currency',
        'status',
        'expires_at',
        'created_at',
        'paid_at',
    )
    list_filter = ('status', 'currency', 'expires_at', 'created_at', 'paid_at')
    search_fields = (
        'id',
        'user__email',
        'user__slack_id',
        'slack_user_id',
        'pack_id',
        'stripe_checkout_session_id',
        'checkout_request_id',
    )
    readonly_fields = (
        'id',
        'user',
        'slack_user_id',
        'pack_id',
        'points_amount',
        'amount_cents',
        'currency',
        'status',
        'stripe_checkout_session_id',
        'stripe_checkout_session_url',
        'checkout_request_id',
        'terms_version_accepted',
        'terms_accepted_at',
        'privacy_version_accepted',
        'privacy_accepted_at',
        'purchase_from',
        'ledger_entry',
        'metadata',
        'expires_at',
        'paid_at',
        'created_at',
        'updated_at',
    )
    ordering = ('-created_at',)


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ('id', 'title', 'points', 'portfolio', 'status', 'assigned_to_display', 'created_at')
    list_filter = ('status', 'portfolio', 'created_at')
    search_fields = ('title', 'description', 'created_by_user_id', 'assigned_to_user_id')
    readonly_fields = ('id', 'created_at', 'updated_at', 'closed_at')
    ordering = ('-created_at',)
    
    def assigned_to_display(self, obj):
        if obj.assigned_user:
            return obj.assigned_user.email
        return obj.assigned_to_user_id or '-'
    assigned_to_display.short_description = 'Assigned To'


@admin.register(TaskSubmission)
class TaskSubmissionAdmin(admin.ModelAdmin):
    list_display = ('id', 'task', 'user', 'status', 'created_at', 'approved_at')
    list_filter = ('status', 'created_at')
    search_fields = ('task__title', 'user__email', 'submission_text')
    readonly_fields = ('id', 'created_at')
    ordering = ('-created_at',)


@admin.register(Ledger)
class LedgerAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'delta_display', 'kind', 'source', 'description_short', 'created_at')
    list_filter = ('kind', 'source', 'created_at')
    search_fields = ('user__email', 'description', 'idempotency_key')
    # Ledger rows are append-only financial records. Keep both the exact
    # microroo fields and every deprecated whole-Roo/legacy projection visible
    # for audit, but never writable through a ModelForm.
    readonly_fields = tuple(field.name for field in Ledger._meta.fields)
    ordering = ('-created_at',)

    def delta_display(self, obj):
        if obj.delta > 0:
            return format_html('<span style="color: green;">+{}</span>', obj.delta)
        return format_html('<span style="color: red;">{}</span>', obj.delta)
    delta_display.short_description = 'Delta'
    
    def description_short(self, obj):
        if len(obj.description) > 50:
            return obj.description[:50] + '...'
        return obj.description
    description_short.short_description = 'Description'
    
    def has_add_permission(self, request):
        return False  # Ledger entries should only be created via services
    
    def has_delete_permission(self, request, obj=None):
        return False  # Ledger is append-only


@admin.register(BoostPostAdmission)
class BoostPostAdmissionAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'poster_slack_id',
        'status',
        'charged_points',
        'discount_applied',
        'new_balance',
        'created_at',
    )
    list_filter = ('status', 'discount_applied', 'created_at')
    search_fields = (
        'submission_key',
        'poster_slack_id',
        'channel_id',
        'root_message_ts',
        'social_post_url',
    )
    readonly_fields = [field.name for field in BoostPostAdmission._meta.fields]
    ordering = ('-created_at',)


@admin.register(CoworkingDayCapacity)
class CoworkingDayCapacityAdmin(admin.ModelAdmin):
    list_display = ('date', 'capacity', 'notes', 'created_at')
    list_filter = ('created_at',)
    search_fields = ('notes',)
    ordering = ('date',)


@admin.register(CoworkingBooking)
class CoworkingBookingAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'date', 'status', 'points_cost', 'created_at', 'cancelled_at')
    list_filter = ('status', 'date', 'created_at')
    search_fields = ('user__email', 'user__slack_id')
    readonly_fields = [field.name for field in CoworkingBooking._meta.fields]
    ordering = ('-date',)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MeetingRoom)
class MeetingRoomAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'is_active', 'updated_at')
    list_editable = ('is_active',)
    search_fields = ('name', 'slug')
    readonly_fields = ('id', 'created_at', 'updated_at')
    ordering = ('name',)


@admin.register(MeetingRoomBlock)
class MeetingRoomBlockAdmin(admin.ModelAdmin):
    list_display = ('room', 'starts_at', 'ends_at', 'reason', 'created_at')
    list_filter = ('room', 'starts_at')
    search_fields = ('room__name', 'reason')
    readonly_fields = ('id', 'created_at', 'updated_at')
    ordering = ('starts_at',)

    def changeform_view(
        self,
        request,
        object_id=None,
        form_url='',
        extra_context=None,
    ):
        try:
            return super().changeform_view(
                request,
                object_id=object_id,
                form_url=form_url,
                extra_context=extra_context,
            )
        except ValidationError as exc:
            self.message_user(
                request,
                '; '.join(exc.messages),
                level=messages.ERROR,
            )
            return redirect(request.path)


@admin.register(MeetingRoomBooking)
class MeetingRoomBookingAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'room', 'user', 'starts_at', 'ends_at', 'status',
        'points_cost', 'created_at',
    )
    list_filter = ('room', 'status', 'starts_at')
    search_fields = (
        'id', 'client_request_id', 'user__email', 'user__slack_id',
    )
    readonly_fields = [field.name for field in MeetingRoomBooking._meta.fields]
    ordering = ('-starts_at',)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TaskTemplate)
class TaskTemplateAdmin(admin.ModelAdmin):
    list_display = ('name', 'alias', 'points', 'is_active', 'description')
    list_editable = ('points', 'is_active')
    search_fields = ('name', 'alias', 'description')
    ordering = ('name',)


@admin.register(RewardsCatalog)
class RewardsCatalogAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'cost_points', 'stock_remaining', 'fulfillment', 'is_active', 'max_per_user')
    list_editable = ('cost_points', 'stock_remaining', 'is_active')
    list_filter = ('fulfillment', 'is_active')
    search_fields = ('code', 'name', 'description')
    ordering = ('cost_points',)


@admin.register(RewardRedemption)
class RewardRedemptionAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'reward', 'quantity', 'status', 'requested_at', 'approved_at')
    list_filter = ('status', 'reward', 'requested_at')
    search_fields = ('user__email', 'reward__name', 'notes')
    readonly_fields = ('id', 'requested_at', 'ledger_entry')
    ordering = ('-requested_at',)


@admin.register(QuestProgress)
class QuestProgressAdmin(admin.ModelAdmin):
    list_display = ('slack_user_id', 'quest_id', 'current_count', 'completed', 'completed_at', 'first_progress_at')
    list_filter = ('quest_id', 'completed')
    search_fields = ('slack_user_id', 'quest_id')
    readonly_fields = ('first_progress_at', 'created_at', 'updated_at')
    ordering = ('-updated_at',)
