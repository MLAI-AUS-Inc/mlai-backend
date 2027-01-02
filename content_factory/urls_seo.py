from django.urls import path

from . import seo_views as views
from .used_topics import SEOUsedTopicsView

urlpatterns = [
    path('keywords/', views.SEOKeywordListView.as_view(), name='seo_keyword_list'),
    path('keywords/bulk/', views.SEOKeywordBulkUpsertView.as_view(), name='seo_keyword_bulk_upsert'),
    path('keywords/research-feedback/', views.SEOKeywordResearchFeedbackView.as_view(), name='seo_keyword_research_feedback'),
    path('topic-feedback/', views.SEOTopicFeedbackView.as_view(), name='seo_topic_feedback'),
    path('topic-feedback/<uuid:pk>/restore/', views.SEOTopicFeedbackRestoreView.as_view(), name='seo_topic_feedback_restore'),
    path('keywords/<uuid:pk>/', views.SEOKeywordDetailView.as_view(), name='seo_keyword_detail'),
    path('keywords/<uuid:pk>/status/', views.SEOKeywordStatusUpdateView.as_view(), name='seo_keyword_status_update'),
    path('topics/used-up/', SEOUsedTopicsView.as_view(), name='seo_used_topics'),
    path('clusters/', views.SEOClusterListView.as_view(), name='seo_cluster_list'),
    path('clusters/bulk/', views.SEOClusterBulkUpsertView.as_view(), name='seo_cluster_bulk_upsert'),
    path('islands/', views.SEOContentIslandListView.as_view(), name='seo_content_island_list'),
    path('islands', views.SEOContentIslandListView.as_view(), name='seo_content_island_list_no_slash'),
    path('islands/bulk/', views.SEOContentIslandBulkSyncView.as_view(), name='seo_content_island_bulk_sync'),
    path('islands/bulk', views.SEOContentIslandBulkSyncView.as_view(), name='seo_content_island_bulk_sync_no_slash'),
    path('articles/', views.SEOWrittenArticleCreateView.as_view(), name='seo_article_create'),
    path('dashboard/', views.SEODashboardView.as_view(), name='seo_dashboard'),
]
