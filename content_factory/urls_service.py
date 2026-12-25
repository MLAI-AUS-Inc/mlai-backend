from django.urls import path

from . import service_views as views
from .article_voice_reshape_views import VoiceReshapeRequestView, VoiceReshapeStatusView

urlpatterns = [
    path("runs/<str:run_id>/voice-reshape", VoiceReshapeRequestView.as_view()),
    path("runs/<str:run_id>/voice-reshape/<str:request_id>", VoiceReshapeStatusView.as_view()),
    path("runs/<str:run_id>/voice-reshape/<str:request_id>/outcome", VoiceReshapeStatusView.as_view(outcome=True)),
    path('service/config/', views.ContentFactoryServiceConfigView.as_view(), name='content_factory_service_config'),
    path('service/config', views.ContentFactoryServiceConfigView.as_view(), name='content_factory_service_config_no_slash'),
    path('org/config/', views.ContentFactoryOrgConfigView.as_view(), name='content_factory_org_config'),
    path('org/config', views.ContentFactoryOrgConfigView.as_view(), name='content_factory_org_config_no_slash'),
    path('healing-records/', views.ContentFactoryHealingRecordView.as_view(), name='content_factory_healing_records'),
    path('healing-records', views.ContentFactoryHealingRecordView.as_view(), name='content_factory_healing_records_no_slash'),
    path('orgs/domains/', views.ContentFactoryOrgDomainsView.as_view(), name='content_factory_org_domains'),
    path('orgs/domains', views.ContentFactoryOrgDomainsView.as_view(), name='content_factory_org_domains_no_slash'),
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
    path('runs/<str:run_id>/', views.ContentFactoryRunView.as_view(), name='content_factory_run'),
    path('runs/<str:run_id>', views.ContentFactoryRunView.as_view(), name='content_factory_run_no_slash'),
    path('runs/<str:run_id>/valley-jobs/', views.ContentFactoryRunValleyJobView.as_view(), name='content_factory_run_valley_jobs'),
    path('runs/<str:run_id>/valley-jobs', views.ContentFactoryRunValleyJobView.as_view(), name='content_factory_run_valley_jobs_no_slash'),
]
