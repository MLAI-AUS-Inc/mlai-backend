"""Explicitly reviewed legacy view classes available to My startup.

Adding a legacy endpoint does not automatically widen the Chat credential scope.
The API aliases keep serializers, permissions, throttles and domain services.
"""

MARKETING_VIEWS = frozenset(
    (
        "OlderPageView",
        "ArticlePicturesView",
        "ArticleVoiceAgentView",
        "CompanyBillingView",
        "ContentIslandRemoveView",
        "ContentIslandResearchAdoptView",
        "ContentIslandResearchView",
        "CustomContentIslandView",
        "EditorialArticlesView",
        "EditorialBriefSuggestionView",
        "EditorialCatalogApprovalView",
        "EditorialCatalogView",
        "EditorialFirstAudienceView",
        "VibeMarketingAbnLookupView",
        "VibeMarketingArticleView",
        "VibeMarketingAuthorPhotoPreviewView",
        "VibeMarketingAutofillView",
        "VibeMarketingBaselineGoogleRefreshView",
        "VibeMarketingBaselineHistoryView",
        "VibeMarketingBaselineSkipView",
        "VibeMarketingBaselineView",
        "VibeMarketingBootstrapView",
        "VibeMarketingCompanyAvatarView",
        "VibeMarketingDiscoveryView",
        "VibeMarketingLearnedRuleDetailView",
        "VibeMarketingLearnedRulesView",
        "VibeMarketingLocationLookupView",
        "VibeMarketingNotificationChannelDetailView",
        "VibeMarketingNotificationChannelResendView",
        "VibeMarketingNotificationChannelVerifyView",
        "VibeMarketingNotificationChannelsView",
        "VibeMarketingRunCancelView",
        "VibeMarketingRunView",
        "VibeMarketingSettingsView",
        "VibeMarketingTopicFeedbackRestoreView",
        "VibeMarketingTopicFeedbackView",
        "VibeMarketingWrittenArticleDiscardView",
        "VibeMarketingAnalyticsDisableView",
        "VibeMarketingAnalyticsEnableView",
        "VibeMarketingAnalyticsReportDetailView",
        "VibeMarketingAnalyticsReportsView",
        "VibeMarketingAnalyticsStatusView",
        "VibeMarketingAnalyticsSummaryView",
        "VibeMarketingArticleAnalyticsView",
        "VibeMarketingSearchConsoleVerifyView",
    )
)
FOUNDER_VIEWS = frozenset(
    {
        "FounderToolsBootstrapView",
        "FounderToolsProfileView",
        "FounderToolsCompanyView",
        "FounderToolsCompanyDetailView",
        "FounderToolsActiveCompanyView",
        "FounderWebsiteLeadView",
        "FounderWebsitePreflightView",
    }
)
POINTS_VIEWS = frozenset(
    {"PointsPacksView", "CurrentUserBalanceView", "CurrentUserPurchaseView"}
)
ACCOUNT_VIEWS = frozenset({"CurrentUserView", "UpdateProfileView"})
LINK_VIEWS = frozenset(
    {
        "SlackFounderLinkStatusView",
        "SlackFounderLinkPreviewView",
        "SlackFounderLinkCompleteView",
    }
)
CONNECTOR_VIEWS = frozenset(
    {
        "ConnectorSourcesStatusView",
        "GoogleAnalyticsPropertyListView",
        "GoogleAnalyticsPropertySelectionView",
        "SlackChannelListView",
        "SlackChannelSelectionView",
    }
)
