from django.contrib import admin

from .models import GrantScanRun


@admin.register(GrantScanRun)
class GrantScanRunAdmin(admin.ModelAdmin):
    list_display = ("run_date", "status", "trigger_source", "post_to_slack", "created_at", "completed_at")
    list_filter = ("status", "trigger_source")
    readonly_fields = [field.name for field in GrantScanRun._meta.fields]

    def has_add_permission(self, request):
        return False
