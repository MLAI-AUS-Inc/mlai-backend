"""Explicit paths only: no arbitrary proxy, admin, billing, or worker endpoints."""
from django.urls import path
from . import my_startup_journey_views as journey
from . import my_startup_views as views
from . import my_startup_research_views as research
from . import my_startup_reviewed_views as reviewed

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
    ("vibe-marketing/company-billing", views.CompanyBillingView),
    ("vibe-marketing/article", views.ArticleView),
    ("vibe-marketing/notifications/channels", views.NotificationChannelsView),
    ("vibe-marketing/notifications/channels/<uuid:channel_id>", views.NotificationChannelView),
    ("vibe-marketing/notifications/channels/<uuid:channel_id>/verify", views.VerifyNotificationChannelView),
    ("vibe-marketing/notifications/channels/<uuid:channel_id>/resend", views.ResendNotificationChannelView),
    ("vibe-marketing/learned-rules", views.LearnedRulesView),
    ("vibe-marketing/learned-rules/<int:rule_id>", views.LearnedRuleView),
    ("integrations/sources/status", views.SourcesStatusView),
    ("vibe-marketing/lookups/locations", views.LocationsView),
    ("vibe-marketing/lookups/abns", views.AbnsView),
    ("vibe-marketing/runs/<str:run_id>", views.RunView),
    ("vibe-marketing/runs/<str:run_id>/cancel", views.CancelRunView),
    # The founder's home page and the first article's card.
    ("journey", journey.FounderJourneyView),
    ("article-workspace", reviewed.ReviewedWorkspaceView),
    ("article-library", reviewed.ReviewedLibraryView),
    ("article-briefs/<uuid:brief_id>/quote", reviewed.ReviewedQuoteView),
    ("article-briefs/<uuid:brief_id>/order", reviewed.ReviewedOrderView),
    ("article-requests/<str:request_id>", reviewed.ReviewedReceiptView),
    ("article-requests/<str:request_id>/control", reviewed.ReviewedControlView),
    ("article-requests/<str:request_id>/search", reviewed.ArticleSearchView),
    ("article-research/<str:run_id>/search", reviewed.ArticleSearchView),
    ("article-ideas", reviewed.ArticleIdeasView),
    ("article-research/<str:run_id>/feedback", reviewed.ReviewedFeedbackView),
    ("article-briefs", research.ArticleBriefsView),
    ("article-briefs/<uuid:brief_id>", research.ArticleBriefView),
    ("article-research/<str:run_id>", research.ArticleResearchView),
    ("first-article", journey.FirstArticleCardView),
    ("first-article/start", journey.FirstArticleStartView),
    ("first-article/profile-intake", journey.FirstArticleProfileIntakeView),
    ("first-article/switch-topic", journey.FirstArticleSwitchTopicView),
)

urlpatterns = [path(route + suffix, view.as_view()) for route, view in ROUTES for suffix in ("", "/")]

from content_factory.lazy_views import lazy_view  # noqa: E402

urlpatterns += [path(route, lazy_view("founder_tools.startup_team_views", view)) for route, view in (
    ("team/", "TeamView"),
    ("team/requests/", "JoinRequestView"),
    ("team/requests/status/", "JoinRequestStatusView"),
    ("team/requests/<uuid:request_id>/decision/", "JoinRequestDecisionView"),
    ("team/members/<uuid:member_id>/", "TeamMemberView"),
    ("team/invite-link/", "InviteLinkView"),
    ("team/join/", "InviteJoinView"),
    ("team/invitations/", "TeamInvitationView"),
    ("team/invitations/<uuid:invitation_id>/", "TeamInvitationCancelView"),
    ("team/invitations/<uuid:invitation_id>/resend/", "TeamInvitationResendView"),
    ("team/invitations/<uuid:public_id>/accept/", "TeamInvitationAcceptView"),
)]
