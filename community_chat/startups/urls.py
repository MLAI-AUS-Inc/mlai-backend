from django.urls import path
from . import views
from .blockers import PulseBlockerView
from .agent_connections import AgentConnectionView, AgentAuthorizationView, AgentDraftTaskView
from .public_views import PublicUpdateView
from .connections import ConnectView, DisconnectView, connect_browser
from .runs import AcknowledgeRunView, RunsView

urlpatterns = [
    path("financial-refresh/", views.RefreshFinancialsView.as_view()),
    path("financial-refresh/<str:refresh_id>/", views.RefreshFinancialsStatusView.as_view()),
    path("agent-connection/", AgentConnectionView.as_view(), name="chat_startups_agent_connection"),
    path("agent-connection/authorization/<str:request_id>/", AgentAuthorizationView.as_view(), name="chat_startups_agent_authorization"),
    path("agent-draft-task/", AgentDraftTaskView.as_view(), name="chat_startups_agent_draft_task"),
    path("public/<int:update_id>/", PublicUpdateView.as_view(), name="chat_startups_public_update"),
    path("connect/browser/", connect_browser, name="chat_startups_connect_browser"),
    path("connect/<str:provider>/", ConnectView.as_view()),
    path("bootstrap/", views.BootstrapView.as_view(), name="chat_startups_bootstrap"),
    path("companies/", views.CompaniesView.as_view(), name="chat_startups_companies"),
    path("active-company/", views.ActiveCompanyView.as_view()),
    path("settings/", views.SettingsView.as_view()),
    path("sources/", views.SourcesView.as_view()),
    path("sources/<str:provider>/", DisconnectView.as_view()),
    path("blocker/", PulseBlockerView.as_view()),
    path("updates/", views.UpdatesView.as_view(), name="chat_startups_updates"),
    path("updates/<int:update_id>/", views.UpdateView.as_view(), name="chat_startups_update"),
    path("updates/<int:update_id>/publish/", views.PublishView.as_view(), name="chat_startups_publish"),
    path("community/", views.CommunityView.as_view(), name="chat_startups_community"),
    path("generate/", views.GenerateView.as_view()),
    path("runs/", RunsView.as_view(), name="chat_startups_runs"),
    path("runs/active/", views.ActiveRunView.as_view()),
    path("runs/<str:run_id>/", views.RunView.as_view()),
    path("runs/<str:run_id>/results/", views.ResultsView.as_view()),
    path("runs/<str:run_id>/retry/", views.ResumeView.as_view()),
    path("runs/<str:run_id>/cancel/", views.CancelView.as_view()),
    path("runs/<str:run_id>/acknowledge/", AcknowledgeRunView.as_view()),
    path("documents/", views.DocumentsView.as_view()),
    path("documents/session/", views.UploadSessionView.as_view()),
    path("documents/complete/", views.UploadCompleteView.as_view()),
]
