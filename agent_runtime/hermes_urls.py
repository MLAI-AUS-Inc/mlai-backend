"""Intentionally small. Never include the general OAuth/automation URL collection here."""
from django.urls import path

from . import hermes_views as views
from .model_proxy import model_chat_completions


urlpatterns = [
    path("connected/", views.Connected.as_view(), name="roo-hermes-connected"),
    path("channels/", views.Channels.as_view()),
    path("grants/<uuid:grant_id>/tasks/", views.Tasks.as_view()),
    path("grants/<uuid:grant_id>/revoke/", views.Revoke.as_view()),
    path("tasks/<uuid:task_id>/cancel/", views.Cancel.as_view()),
    path("grants/<uuid:grant_id>/responsibilities/", views.Schedule.as_view()),
    path("responsibilities/<uuid:responsibility_id>/stop/", views.Stop.as_view()),
    path("internal/tasks/admit-slack/", views.Admit.as_view()),
    path("internal/tasks/claim/", views.Claim.as_view()),
    path("internal/tasks/<uuid:task_id>/heartbeat/", views.Heartbeat.as_view()),
    path("internal/tasks/<uuid:task_id>/complete/", views.Complete.as_view()),
    path("internal/tasks/<uuid:task_id>/fail/", views.Fail.as_view()),
    path("mcp/", views.Tools.as_view()),
    path("model/v1/chat/completions", model_chat_completions, {"hermes_only": True}),
]
