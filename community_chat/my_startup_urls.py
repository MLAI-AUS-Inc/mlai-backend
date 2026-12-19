"""Explicit paths only: no arbitrary proxy, admin, billing, or worker endpoints."""
from django.urls import path
from . import my_startup_journey_views as journey
from . import my_startup_views as views

ROUTES = (
    ("auth/me", views.AccountView),
    ("points/me/balance", views.BalanceView),
    ("points/me/activity", views.PointsActivityView),
    ("founder-tools/bootstrap", views.FounderBootstrapView),
    ("founder-tools/profile", views.ProfileView),
    ("founder-tools/companies", views.CompaniesView),
    ("founder-tools/active-company", views.ActiveCompanyView),
    ("vibe-marketing/bootstrap", views.BootstrapView),
    ("vibe-marketing/settings", views.SettingsView),
    ("vibe-marketing/autofill", views.ResearchView),
    ("vibe-marketing/company/avatar", views.AvatarView),
    ("vibe-marketing/authors/photo-preview", views.AuthorPhotoPreviewView),
    ("vibe-marketing/github/connect", views.GitHubConnectView),
    ("vibe-marketing/github/repos", views.RepositoriesView),
    ("vibe-marketing/github/repository", views.RepositoryView),
    ("vibe-marketing/website-metrics", views.WebsiteMetricsView),
    ("vibe-marketing/company-billing", views.CompanyBillingView),
    ("vibe-marketing/article", views.ArticleView),
    ("vibe-marketing/website-connection", views.WebsiteConnectionView),
    ("vibe-marketing/website-connection/removal", views.WebsiteArticleRemovalView),
    ("vibe-marketing/website-connection/recovery", views.ArticleRecoveryView),
    ("vibe-marketing/website-connection/usage", views.WebsiteCostUsageView),
    ("vibe-marketing/website-connection/operations/<uuid:operation_id>", views.WebsiteConnectionOperationView),
    ("vibe-marketing/website-connection/<str:action>", views.WebsiteConnectionActionView),
    ("vibe-marketing/notifications/channels", views.NotificationChannelsView),
    ("vibe-marketing/notifications/channels/delivery", views.NotificationDeliveryView),
    ("vibe-marketing/notifications/channels/<uuid:channel_id>", views.NotificationChannelView),
    ("vibe-marketing/notifications/channels/<uuid:channel_id>/verify", views.VerifyNotificationChannelView),
    ("vibe-marketing/notifications/channels/<uuid:channel_id>/resend", views.ResendNotificationChannelView),
    ("vibe-marketing/notifications/automation", views.AutomationStatusView),
    ("vibe-marketing/learned-rules", views.LearnedRulesView),
    ("vibe-marketing/learned-rules/<int:rule_id>", views.LearnedRuleView),
    ("integrations/sources/status", views.SourcesStatusView),
    ("vibe-marketing/lookups/locations", views.LocationsView),
    ("vibe-marketing/lookups/abns", views.AbnsView),
    ("vibe-marketing/runs/<str:run_id>", views.RunView),
    ("vibe-marketing/runs/<str:run_id>/article-review", views.ArticleReviewView),
    ("runs/<str:run_id>/article/download", views.ArticleDownloadView),
    ("vibe-marketing/runs/<str:run_id>/article-review/preview-lease", views.ArticlePreviewView),
    ("vibe-marketing/runs/<str:run_id>/comments", views.ArticleCommentsView),
    ("vibe-marketing/runs/<str:run_id>/comments/<uuid:comment_id>", views.ArticleCommentView),
    ("vibe-marketing/runs/<str:run_id>/cancel", views.CancelRunView),
    # P1 founder journey (each answers 404 while its flag is off).
    ("journey", journey.FounderJourneyView),
    ("founder-journey/opt-in", journey.FounderJourneyOptInView),
    ("first-article", journey.FirstArticleCardView),
    ("first-article/start", journey.FirstArticleStartView),
    ("first-article/profile-intake", journey.FirstArticleProfileIntakeView),
    ("first-article/switch-topic", journey.FirstArticleSwitchTopicView),
)

urlpatterns = [path(route + suffix, view.as_view()) for route, view in ROUTES for suffix in ("", "/")]

urlpatterns += [path(f"vibe-marketing/runs/<str:run_id>/{action}{suffix}",
    views.ArticleRunActionView.as_view(), {"action": action})
    for action in ("approve", "publish-pr", "resume", "restart", "deny") for suffix in ("", "/")]

# P2 (IF-P2-25): routes whose views ship in later P2 packages; each answers 404 until then.
from content_factory.lazy_views import lazy_view  # noqa: E402

urlpatterns += [path("runs/<str:run_id>/publish-reviewed/",
    lazy_view("content_factory.publish_reviewed_draft_views", "PublishReviewedDraftView"))]
urlpatterns += [path(route, lazy_view("founder_tools.startup_team_views", view)) for route, view in (
    ("team/", "TeamView"),
    ("team/requests/", "JoinRequestView"),
    ("team/requests/<uuid:request_id>/decision/", "JoinRequestDecisionView"),
    ("team/members/<uuid:member_id>/", "TeamMemberView"),
    ("team/invite-link/", "InviteLinkView"),
    ("team/join/", "InviteJoinView"),
    ("team/invitations/", "TeamInvitationView"),
    ("team/invitations/<uuid:invitation_id>/", "TeamInvitationCancelView"),
    ("team/invitations/<uuid:invitation_id>/resend/", "TeamInvitationResendView"),
    ("team/invitations/<uuid:public_id>/accept/", "TeamInvitationAcceptView"),
)]
