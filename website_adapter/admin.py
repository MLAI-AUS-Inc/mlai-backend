"""For our staff: what happens on a founder's website, and another go at work that waits for us."""
from django.contrib import admin, messages

from . import connecting, queue
from .models import WebsiteChange, WebsiteJob, WebsiteSetup


class _ToRead(admin.ModelAdmin):
    """Nothing is changed by hand here: these rows say what is in a founder's code."""

    search_fields = ("connection__github_repo", "connection__organization__name", "connection__organization__domain")
    list_select_related = ("connection",)

    @admin.display(ordering="connection__github_repo")
    def website(self, row):
        return row.connection.github_repo

    def has_add_permission(self, request):
        return False

    has_change_permission = has_delete_permission = lambda self, request, obj=None: False


@admin.register(WebsiteJob)
class WebsiteJobAdmin(_ToRead):
    list_display = ("created_at", "website", "kind", "state", "problem", "step", "attempts", "not_before")
    list_filter = ("state", "kind", "problem")
    exclude = ("saved", "request")
    actions = ("try_again",)

    def get_queryset(self, request):
        return super().get_queryset(request).defer("saved", "request")

    def has_again_permission(self, request):
        return request.user.has_perm("website_adapter.change_websitejob")

    @admin.action(description="Try again now", permissions=["again"])
    def try_again(self, request, jobs):
        for job in jobs:
            queue.again(job)


@admin.register(WebsiteChange)
class WebsiteChangeAdmin(_ToRead):
    list_display = ("website", "number", "kind", "state", "article_id", "updated_at")
    list_filter = ("state", "kind", "imported")
    exclude = ("contents",)

    def get_queryset(self, request):
        return super().get_queryset(request).defer("contents", "made")


@admin.register(WebsiteSetup)
class WebsiteSetupAdmin(_ToRead):
    list_display = ("website", "method_version", "prepared_at", "updated_at")
    exclude = ("look", "method")
    actions = ("work_out_again",)

    def get_queryset(self, request):
        return super().get_queryset(request).defer("look", "method")

    def has_again_permission(self, request):
        return request.user.has_perm("website_adapter.change_websitesetup")

    @admin.action(description="Work out this website again, from the start", permissions=["again"])
    def work_out_again(self, request, setups):
        for setup in setups.select_related("connection"):
            try:
                connecting.start_over(setup.connection, request.user)
            except connecting.CantConnect as why:
                self.message_user(request, f"{setup.connection.github_repo}: {why}", messages.WARNING)
