from django.urls import path

from . import service_views as views
from .website_views import WebsiteConnectionAuthorizeView, WebsiteMutationView
from .repo_health_views import RepoHealthProbeView
from .website_current import WebsiteCurrentConnectionView
from .website_verification import WebsiteCiAttestationView
from .website_runtime_observation import WebsiteRuntimeObservationView
from .preview_domain_claim import PreviewDomainClaimServiceView
from .run_execution_control_views import RunExecutionTicketView

from .reviewed_article_pr_views import ReviewedArticlePRAuthorityView

from .article_preview_recovery_views import PreviewRecoveryServiceView
from .article_voice_reshape_views import VoiceReshapeRequestView, VoiceReshapeStatusView

urlpatterns = [
    path("runs/<str:run_id>/voice-reshape", VoiceReshapeRequestView.as_view()),
    path("runs/<str:run_id>/voice-reshape/<str:request_id>", VoiceReshapeStatusView.as_view()),
    path("runs/<str:run_id>/voice-reshape/<str:request_id>/outcome", VoiceReshapeStatusView.as_view(outcome=True)),
    path("runs/<str:run_id>/preview-recovery/authorize", PreviewRecoveryServiceView.as_view()),
    path("runs/<str:run_id>/preview-recovery/token", PreviewRecoveryServiceView.as_view(operation="token")),
    path("runs/<str:run_id>/preview-recovery/result", PreviewRecoveryServiceView.as_view(operation="result")),
    path("reviewed-article-pr/authorize", ReviewedArticlePRAuthorityView.as_view()),
    path("reviewed-article-pr/token", ReviewedArticlePRAuthorityView.as_view(credential=True)),
    path("repo-health/authorize", RepoHealthProbeView.as_view()),
    path("repo-health/result", RepoHealthProbeView.as_view(complete=True)),
    path('articles/runtime-observation/', WebsiteRuntimeObservationView.as_view(), name='articles_runtime_observation'),
    path('preview-domain-claim/', PreviewDomainClaimServiceView.as_view(), name='content_factory_preview_domain_claim'),
    path('preview-domain-claim', PreviewDomainClaimServiceView.as_view()),
    path('connections/current', WebsiteCurrentConnectionView.as_view()),
    path('connections/current/', WebsiteCurrentConnectionView.as_view()),
    path('connections/ci-attestation', WebsiteCiAttestationView.as_view()),
    path('connections/ci-attestation/', WebsiteCiAttestationView.as_view()),
    path('connections/authorize', WebsiteConnectionAuthorizeView.as_view(), name='website_connection_authorize'),
    path('connections/authorize/', WebsiteConnectionAuthorizeView.as_view()),
    path('connections/mutations', WebsiteMutationView.as_view(), name='website_connection_mutation'),
    path('connections/mutations/', WebsiteMutationView.as_view()),
    path('service/config/', views.ContentFactoryServiceConfigView.as_view(), name='content_factory_service_config'),
    path('service/config', views.ContentFactoryServiceConfigView.as_view(), name='content_factory_service_config_no_slash'),
    path('org/config/', views.ContentFactoryOrgConfigView.as_view(), name='content_factory_org_config'),
    path('org/config', views.ContentFactoryOrgConfigView.as_view(), name='content_factory_org_config_no_slash'),
    path('healing-records/', views.ContentFactoryHealingRecordView.as_view(), name='content_factory_healing_records'),
    path('healing-records', views.ContentFactoryHealingRecordView.as_view(), name='content_factory_healing_records_no_slash'),
    path('learning-entries/', views.ContentFactoryLearningEntryView.as_view(), name='content_factory_learning_entries'),
    path('learning-entries', views.ContentFactoryLearningEntryView.as_view(), name='content_factory_learning_entries_no_slash'),
    path('org/components/', views.ContentFactoryComponentsView.as_view(), name='content_factory_components'),
    path('org/components', views.ContentFactoryComponentsView.as_view(), name='content_factory_components_no_slash'),
    path('org/components/<str:name>/', views.ContentFactoryComponentDetailView.as_view(), name='content_factory_component_detail'),
    path('org/components/<str:name>', views.ContentFactoryComponentDetailView.as_view(), name='content_factory_component_detail_no_slash'),
    path('org/github-status/', views.ContentFactoryGitHubStatusView.as_view(), name='content_factory_github_status'),
    path('org/github-status', views.ContentFactoryGitHubStatusView.as_view(), name='content_factory_github_status_no_slash'),
    path('github/reconnect/', views.ContentFactoryGitHubReconnectView.as_view(), name='content_factory_github_reconnect'),
    path('github/reconnect', views.ContentFactoryGitHubReconnectView.as_view(), name='content_factory_github_reconnect_no_slash'),
    path('oauth/initiate/', views.ContentFactoryOAuthInitiateView.as_view(), name='content_factory_oauth_initiate'),
    path('oauth/initiate', views.ContentFactoryOAuthInitiateView.as_view(), name='content_factory_oauth_initiate_no_slash'),
    path('org/connect-github/', views.ContentFactoryConnectGitHubView.as_view(), name='content_factory_connect_github'),
    path('org/connect-github', views.ContentFactoryConnectGitHubView.as_view(), name='content_factory_connect_github_no_slash'),
    path('orgs/domains/', views.ContentFactoryOrgDomainsView.as_view(), name='content_factory_org_domains'),
    path('orgs/domains', views.ContentFactoryOrgDomainsView.as_view(), name='content_factory_org_domains_no_slash'),
    path('scheduled-discovery/replay/', views.ScheduledDiscoveryReplayView.as_view(), name='content_factory_scheduled_discovery_replay'),
    path('scheduled-discovery/replay', views.ScheduledDiscoveryReplayView.as_view(), name='content_factory_scheduled_discovery_replay_no_slash'),
    path('research-automations/', views.ResearchAutomationView.as_view(), name='content_factory_research_automations'),
    path('research-automations', views.ResearchAutomationView.as_view(), name='content_factory_research_automations_no_slash'),
    path('automation-actions/', views.ResearchAutomationActionView.as_view(), name='content_factory_automation_action'),
    path('automation-actions', views.ResearchAutomationActionView.as_view(), name='content_factory_automation_action_no_slash'),
    path('notification-channels/verify-email/', views.NotificationChannelEmailVerifyView.as_view(), name='content_factory_notification_channel_verify'),
    path('notification-channels/verify-email', views.NotificationChannelEmailVerifyView.as_view(), name='content_factory_notification_channel_verify_no_slash'),
    path('notification-webhooks/whatsapp/', views.ResearchAutomationWhatsAppWebhookView.as_view(), name='content_factory_whatsapp_webhook'),
    path('notification-webhooks/whatsapp', views.ResearchAutomationWhatsAppWebhookView.as_view(), name='content_factory_whatsapp_webhook_no_slash'),
    path('callback/', views.ContentFactoryCallbackView.as_view(), name='content_factory_callback'),
    path('callback', views.ContentFactoryCallbackView.as_view(), name='content_factory_callback_no_slash'),
    path('github/webhook/', views.ContentFactoryGitHubWebhookView.as_view(), name='content_factory_github_webhook'),
    path('github/webhook', views.ContentFactoryGitHubWebhookView.as_view(), name='content_factory_github_webhook_no_slash'),
    path('token/', views.ContentFactoryTokenView.as_view(), name='content_factory_token'),
    path('token', views.ContentFactoryTokenView.as_view(), name='content_factory_token_no_slash'),
    path('runs/<str:run_id>/', views.ContentFactoryRunView.as_view(), name='content_factory_run'),
    path('runs/<str:run_id>', views.ContentFactoryRunView.as_view(), name='content_factory_run_no_slash'),
    path('runs/<str:run_id>/valley-jobs/', views.ContentFactoryRunValleyJobView.as_view(), name='content_factory_run_valley_jobs'),
    path('runs/<str:run_id>/valley-jobs', views.ContentFactoryRunValleyJobView.as_view(), name='content_factory_run_valley_jobs_no_slash'),
    path('runs/<str:run_id>/preview/', views.ContentFactoryRunPreviewView.as_view(), name='content_factory_run_preview'),
    path('runs/<str:run_id>/preview', views.ContentFactoryRunPreviewView.as_view(), name='content_factory_run_preview_no_slash'),
    path('runs/<str:run_id>/artifacts/', views.ContentFactoryRunArtifactsView.as_view(), name='content_factory_run_artifacts'),
    path('runs/<str:run_id>/artifacts', views.ContentFactoryRunArtifactsView.as_view(), name='content_factory_run_artifacts_no_slash'),
    path('runs/<str:run_id>/execution-ticket/', RunExecutionTicketView.as_view(), name='content_factory_execution_ticket'),
    path('runs/<str:run_id>/execution-ticket', RunExecutionTicketView.as_view()),
    path('runs/<str:run_id>/<str:action>/', views.ContentFactoryRunControlView.as_view(), name='content_factory_run_control'),
    path('runs/<str:run_id>/<str:action>', views.ContentFactoryRunControlView.as_view(), name='content_factory_run_control_no_slash'),
]
