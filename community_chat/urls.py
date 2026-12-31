from .roo_command import RooCommandView
from .project_report_views import ProjectReportView
from .roo_points_views import RooPointsMuteView
from .theme_views import ThemeAcceptanceView, ThemeAdoptionView
from .channel_sections import ChannelSectionsView
from .slack_channel_mirror import SlackChannelArchiveView, SlackChannelStatusView, SlackChannelsView
from .slack_emoji_views import SlackEmojiDirectoryView
from django.urls import include, path
from .apple_iap_views import AppleIapView, AppleIapTransactionView, AppleIapNotificationView
from .play_iap_views import PlayCatalogue, PlayTransaction
from .privacy_views import AccountDeletionView, AiConsentView
from .face_check import face_page, face_step
from .turnstile_widget import email_code_widget
from .email_change_views import EmailChangeView
from .device_management_views import AccountDevicesView, AccountDeviceView
from .onboarding_views import InviteResolveView, MemberOnboardingView
from .account_ban_views import AccountBanView
from .member_entry_view import member_entry_status
from .client_events import ClientEventsView
from .desktop_installs import DesktopHeartbeatView
from .socials_views import (
    PersonalSocialCompleteView, PersonalSocialConnectView,
    SocialsCalendarView, SocialsCancelView, SocialsMoveView, SocialsPostView,
    SocialsImageUploadView, SocialsUploadView, SocialsUploadCompleteView,
)
from .admin_member_progress_views import AdminMemberProgressView
from .admin_wrapped_stats_views import AdminWrappedStatsSendView, AdminWrappedStatsView
from . import wrapped_capture
from .wrapped_views import (
    AdminWrappedDetailView, AdminWrappedListView, AdminWrappedRooNotifyView, AdminWrappedSelfieView,
    AdminWrappedStateView,
    AdminWrappedUploadCompleteView, AdminWrappedUploadView, WrappedConfirmView, WrappedPhotoView,
    WrappedCaptureView, WrappedShareView, WrappedStartView, WrappedUploadView, WrappedView,
)
from .admin_views import (
    AdminAccessView,
    AdminBadgeProposalsView,
    AdminBadgeProposalView,
    AdminRecentBadgesView,
    AdminTeamDigestView,
    AdminTeamMemberView,
    AdminTeamSearchView,
    AdminTeamView,
)
from .message_deletion import ModerateMessageDeleteView
from .permission_views import ChatPermissionsView, RelayChatRoleView, ChatModeratorView, ChatMemberRolesView, ChatAdminView

from .views import (
    AccountSessionLogoutView,
    AccountSessionRefreshView,
    AccountView,
    ChallengeView,
    ConfirmView,
    DeviceAuthAuthorizeView,
    DeviceAuthExchangeView,
    DeviceAuthRenewView,
    DeviceAuthStartView,
    EmailCodeRequestView,
    EmailCodeVerifyView,
    DeviceView,
    InviteView,
    LinkPreviewImageView,
    LinkPreviewFileView,
    link_preview_file_stream,
    LinkPreviewView,
    PasswordAuthView,
    PublicProfileBatchView,
    SessionView,
    SlackOriginMessageDeleteView,
    UpcomingEventsView,
)
from .coding_views import (
    CodingEntitlementView,
    CodingJwksView,
    CodingTurnCreateView,
    CodingTurnFinalizeView,
    CodingTurnTicketRefreshView,
)
from .mentoring_views import (
    MentorApplicationCheckView,
    MentorApplicationView,
    MentorAvailabilityView,
    MentorListView,
    MentorSessionAcceptView,
    MentorSessionCancelView,
    MentorSessionCompleteView,
    MentorSessionFeedbackView,
    MentorSessionDeclineView,
    MentorSessionMeetingRetryView,
    MentorSessionsView,
    MyMentorProfileView,
    MentoringAdminAccessView,
    MentoringAdminApplicationApproveView,
    MentoringAdminApplicationRejectView,
    MentoringAdminApplicationView,
    MentoringAdminApplicationsView,
    MentoringAdminInvitePreviewView,
    MentoringAdminInviteResendView,
    MentoringAdminInviteRevokeView,
    MentoringAdminInvitesView,
    MentoringAdminMembersView,
    MentoringAdminMentorPauseView,
    MentoringAdminMentorUnpauseView,
    MentoringAdminMentorsView,
    MentoringAdminSessionsView,
)
from .mentoring_booking_views import (
    MentorCalendarCopyView,
    MentorBookingQuoteView,
    MentorInstantBookingView,
    MentorBookingAttemptView,
    MentorBookingAttemptListView,
    MentorBookingAttemptCancelView,
)
from .mentoring_calendar_views import (
    MentorCalendarConnectionsView,
    MentorCalendarAuthorizeView,
    MentorCalendarCallbackView,
    MentorCalendarListView,
    MentorCalendarSelectionsView,
    MentorCalendarDisconnectView,
    MentorReadinessView,
    MentorSettingsView,
)
from .arcade_views import (
    ArcadeAcknowledgeView, ArcadeRoundsView, ArcadeSpinView, ArcadeVerificationView,
    LevelUpAcknowledgeView, LevelUpClaimView, LevelUpView,
)
from .home_views import CommunityHomeView
from .event_discount_views import MyEventDiscountsView
from .member_perks_views import MemberPerksView
from .insight_views import TokenInsightsView
from .roo_avatar.views import RooAvatarView
from .roo_avatar.portraits import portrait
from .coworking_views import CoworkingTodayView
from .meeting_room_views import (
    MeetingRoomAvailabilityView,
    MeetingRoomBookView,
    MeetingRoomCancelView,
    MeetingRoomListView,
    MyMeetingRoomBookingsView,
)
from .slack_action_views import SlackMessageActionView
from .slack_delivery import SlackDeliveryView
from .slack_views import SlackAgentBotsView, SlackDmMirrorView, SlackDmStartView, SlackOwnerConversationOpenView, SlackOwnerConversationView, SlackUserDirectoryView, SlackMentionDirectoryView, SlackMentionMembershipView
from .usage_views import (
    TokenUsageHistoryView,
    TokenUsageIngestView,
    TokenUsageLeaderboardView,
    TokenUsageTokenView,
)


urlpatterns = [
    path("", include("community_chat.mentoring_introduction_urls")),
    *[
        path(f"account/email-change/{action}/", EmailChangeView.as_view(action=action),
             name=f"community_chat_email_change_{action.replace('-', '_')}")
        for action in ("status", "start", "verify-current", "confirm", "resend", "cancel")
    ],
    path("training/", include("training.urls")),
    path("mentor/calendar-connections/", MentorCalendarConnectionsView.as_view(), name="community_chat_mentor_calendar_connections"),
    path("mentor/calendar-connections/google/authorize/", MentorCalendarAuthorizeView.as_view(), name="community_chat_mentor_calendar_authorize"),
    path("mentor/calendar-connections/google/callback/", MentorCalendarCallbackView.as_view(), name="community_chat_mentor_calendar_callback"),
    path("mentor/calendar-connections/<int:connection_id>/calendars/", MentorCalendarListView.as_view(), name="community_chat_mentor_calendars"),
    path("mentor/calendar-connections/<int:connection_id>/disconnect/", MentorCalendarDisconnectView.as_view(), name="community_chat_mentor_calendar_disconnect"),
    path("mentor/calendar-selections/", MentorCalendarSelectionsView.as_view(), name="community_chat_mentor_calendar_selections"),
    path("mentor/readiness/", MentorReadinessView.as_view(), name="community_chat_mentor_readiness"),
    path("mentor/settings/", MentorSettingsView.as_view(), name="community_chat_mentor_settings"),
    path("mentor/bookings/quote/", MentorBookingQuoteView.as_view(), name="community_chat_mentor_booking_quote"),
    path("mentor/bookings/", MentorInstantBookingView.as_view(), name="community_chat_mentor_instant_booking"),
    path("mentor/booking-attempts/", MentorBookingAttemptListView.as_view(), name="community_chat_mentor_booking_attempts"),
    path("mentor/booking-attempts/<uuid:attempt_id>/", MentorBookingAttemptView.as_view(), name="community_chat_mentor_booking_attempt"),
    path("mentor/booking-attempts/<uuid:attempt_id>/cancel/", MentorBookingAttemptCancelView.as_view(), name="community_chat_mentor_booking_attempt_cancel"),
    path("mentors/", MentorListView.as_view(), name="community_chat_mentors"),
    path("mentors/<int:mentor_id>/availability/", MentorAvailabilityView.as_view(), name="community_chat_mentor_availability"),
    path("mentor/profile/", MyMentorProfileView.as_view(), name="community_chat_mentor_profile"),
    path("mentor/application/check/", MentorApplicationCheckView.as_view(), name="community_chat_mentor_application_check"),
    path("mentor/application/", MentorApplicationView.as_view(), name="community_chat_mentor_application"),
    path("mentor/sessions/", MentorSessionsView.as_view(), name="community_chat_mentor_sessions"),
    path("mentor/sessions/<uuid:session_id>/calendar.ics", MentorCalendarCopyView.as_view(), name="community_chat_mentor_calendar_copy"),
    path("mentor/sessions/<uuid:session_id>/accept/", MentorSessionAcceptView.as_view(), name="community_chat_mentor_session_accept"),
    path("mentor/sessions/<uuid:session_id>/decline/", MentorSessionDeclineView.as_view(), name="community_chat_mentor_session_decline"),
    path("mentor/sessions/<uuid:session_id>/cancel/", MentorSessionCancelView.as_view(), name="community_chat_mentor_session_cancel"),
    path("mentor/sessions/<uuid:session_id>/meeting/retry/", MentorSessionMeetingRetryView.as_view(), name="community_chat_mentor_session_meeting_retry"),
    path("mentor/sessions/<uuid:session_id>/complete/", MentorSessionCompleteView.as_view(), name="community_chat_mentor_session_complete"),
    path("mentor/sessions/<uuid:session_id>/feedback/", MentorSessionFeedbackView.as_view(), name="community_chat_mentor_session_feedback"),
    path("mentor/admin/access/", MentoringAdminAccessView.as_view(), name="community_chat_mentor_admin_access"),
    path("mentor/admin/members/", MentoringAdminMembersView.as_view(), name="community_chat_mentor_admin_members"),
    path("mentor/admin/invites/", MentoringAdminInvitesView.as_view(), name="community_chat_mentor_admin_invites"),
    path("mentor/admin/invites/preview/", MentoringAdminInvitePreviewView.as_view(), name="community_chat_mentor_admin_invite_preview"),
    path("mentor/admin/invites/<int:invite_id>/resend/", MentoringAdminInviteResendView.as_view(), name="community_chat_mentor_admin_invite_resend"),
    path("mentor/admin/invites/<int:invite_id>/revoke/", MentoringAdminInviteRevokeView.as_view(), name="community_chat_mentor_admin_invite_revoke"),
    path("mentor/admin/applications/", MentoringAdminApplicationsView.as_view(), name="community_chat_mentor_admin_applications"),
    path("mentor/admin/applications/<int:profile_id>/", MentoringAdminApplicationView.as_view(), name="community_chat_mentor_admin_application"),
    path("mentor/admin/applications/<int:profile_id>/approve/", MentoringAdminApplicationApproveView.as_view(), name="community_chat_mentor_admin_application_approve"),
    path("mentor/admin/applications/<int:profile_id>/reject/", MentoringAdminApplicationRejectView.as_view(), name="community_chat_mentor_admin_application_reject"),
    path("mentor/admin/mentors/", MentoringAdminMentorsView.as_view(), name="community_chat_mentor_admin_mentors"),
    path("mentor/admin/mentors/<int:profile_id>/pause/", MentoringAdminMentorPauseView.as_view(), name="community_chat_mentor_admin_mentor_pause"),
    path("mentor/admin/mentors/<int:profile_id>/unpause/", MentoringAdminMentorUnpauseView.as_view(), name="community_chat_mentor_admin_mentor_unpause"),
    path("mentor/admin/sessions/", MentoringAdminSessionsView.as_view(), name="community_chat_mentor_admin_sessions"),
    path("roo/command/", RooCommandView.as_view(), name="community_chat_roo_command"),
    path("roo-avatar/portrait/v1/<str:artwork>", portrait, name="community_chat_roo_portrait"),
    path("roo-avatar/", RooAvatarView.as_view(), name="community_chat_roo_avatar"),
    path("event-discounts/events/<str:event_id>/", MemberPerksView.as_view(), name="community_chat_member_perks"),
    path("event-discounts/", MyEventDiscountsView.as_view(), name="community_chat_event_discounts"),
    path("usage/insights/", TokenInsightsView.as_view(), name="community_chat_token_insights"),
    path("account-bans/", AccountBanView.as_view(), name="community_chat_account_bans"),
    path("account-bans/<int:ban_id>/", AccountBanView.as_view(), name="community_chat_account_ban"),
    path("play-iap/", PlayCatalogue.as_view(), name="community_chat_play_iap"),
    path("play-iap/transactions/", PlayTransaction.as_view(), name="community_chat_play_transaction"),
    path("apple-iap/", AppleIapView.as_view(), name="community_chat_apple_iap"),
    path("apple-iap/transactions/", AppleIapTransactionView.as_view(), name="community_chat_apple_transaction"),
    path("apple-iap/notifications/production/", AppleIapNotificationView.as_view(), {"environment": "production"}),
    path("apple-iap/notifications/sandbox/", AppleIapNotificationView.as_view(), {"environment": "sandbox"}),
    path("account/onboarding/", MemberOnboardingView.as_view(), name="community_chat_onboarding"),
    path("account/invite/resolve/", InviteResolveView.as_view(), name="community_chat_invite_resolve"),
    path("account/deletion/", AccountDeletionView.as_view(), name="community_chat_account_deletion"),
    path("account/ai-consent/", AiConsentView.as_view(), name="community_chat_ai_consent"),
    path("startups/", include("community_chat.startups.urls")),
    path("projects/report/", ProjectReportView.as_view(), name="community_chat_project_report"),
    path("permissions/", ChatPermissionsView.as_view(), name="community_chat_permissions"),
    path("admins/<str:public_key>/", ChatAdminView.as_view(), name="community_chat_admin"),
    path("member-roles/", ChatMemberRolesView.as_view(), name="community_chat_member_roles"),
    path("moderators/<str:public_key>/", ChatModeratorView.as_view(), name="community_chat_moderator"),
    path("relay-roles/<str:public_key>/", RelayChatRoleView.as_view(), name="community_chat_relay_role"),
    path("arcade/level-up/", LevelUpView.as_view()),
    path("arcade/level-up/acknowledge/", LevelUpAcknowledgeView.as_view()),
    path("arcade/level-up/claim/", LevelUpClaimView.as_view()),
    path("arcade/rounds/", ArcadeRoundsView.as_view()),
    path("arcade/rounds/<uuid:round_id>/spin/", ArcadeSpinView.as_view()),
    path("arcade/rounds/<uuid:round_id>/verification/", ArcadeVerificationView.as_view()),
    path("arcade/rounds/<uuid:round_id>/acknowledge/", ArcadeAcknowledgeView.as_view()),
    path("volunteer/", include("community_chat.volunteer.urls")),
    path("crm/", include("community_chat.crm.urls")),
    # MLAI Chat's Admin area; not Django's /admin/ site or the relay's /api/admin/v1.
    path("admin/access/", AdminAccessView.as_view(), name="community_chat_admin_access"),
    path("admin/themes/<slug:theme_id>/accept/", ThemeAcceptanceView.as_view(), name="community_chat_theme_acceptance"),
    path("admin/member-progress/", AdminMemberProgressView.as_view(), name="community_chat_admin_member_progress"),
    path("admin/wrapped-stats/", AdminWrappedStatsView.as_view(), name="community_chat_admin_wrapped_stats"),
    # MLAI Wrapped self-serve (docs/community-chat-wrapped.md): the member's own Wrapped, then the operator's queue.
    path("wrapped/", WrappedView.as_view(), name="community_chat_wrapped"),
    path("wrapped/start/", WrappedStartView.as_view(), name="community_chat_wrapped_start"),
    path("wrapped/capture/", WrappedCaptureView.as_view(), name="wrapped_capture"),
    path("wrapped/upload/", WrappedUploadView.as_view(), name="community_chat_wrapped_upload"),
    path("wrapped/camera/", wrapped_capture.camera, name="wrapped_camera"),
    path("wrapped/camera/step/", wrapped_capture.step, name="wrapped_camera_step"),
    path("wrapped/confirm/", WrappedConfirmView.as_view(), name="community_chat_wrapped_confirm"),
    path("wrapped/share/", WrappedShareView.as_view(), name="community_chat_wrapped_share"),
    path("wrapped/photos/<int:number>/", WrappedPhotoView.as_view(), name="community_chat_wrapped_photo"),
    path("admin/wrapped/", AdminWrappedListView.as_view(), name="community_chat_admin_wrapped"),
    path("admin/wrapped/roo-notify/", AdminWrappedRooNotifyView.as_view(),
         name="community_chat_admin_wrapped_roo_notify"),
    path("admin/wrapped/<uuid:request_id>/", AdminWrappedDetailView.as_view(), name="community_chat_admin_wrapped_detail"),
    path("admin/wrapped/<uuid:request_id>/selfie/", AdminWrappedSelfieView.as_view(),
         name="community_chat_admin_wrapped_selfie"),
    path("admin/wrapped/<uuid:request_id>/upload/", AdminWrappedUploadView.as_view(),
         name="community_chat_admin_wrapped_upload"),
    path("admin/wrapped/<uuid:request_id>/upload/complete/", AdminWrappedUploadCompleteView.as_view(),
         name="community_chat_admin_wrapped_upload_complete"),
    path("admin/wrapped/<uuid:request_id>/state/", AdminWrappedStateView.as_view(),
         name="community_chat_admin_wrapped_state"),
    path(
        "admin/wrapped-stats/media-intel/",
        AdminWrappedStatsSendView.as_view(),
        name="community_chat_admin_wrapped_stats_media_intel",
    ),
    path("shop/", include("shop.member_urls")),
    path("admin/shop/", include("shop.urls")),
    path("admin/socials/", SocialsCalendarView.as_view(), name="community_chat_socials"),
    path("admin/socials/personal/connect/", PersonalSocialConnectView.as_view(),
         name="community_chat_socials_personal_connect"),
    path("admin/socials/personal/complete/", PersonalSocialCompleteView.as_view(),
         name="community_chat_socials_personal_complete"),
    # Old servers ignored unknown fields. Advanced posts must never fall back to text.
    path("admin/socials/posts/", SocialsPostView.as_view(), name="community_chat_socials_post"),
    path("admin/socials/uploads/", SocialsUploadView.as_view(), name="community_chat_socials_upload"),
    path("admin/socials/uploads/image/", SocialsImageUploadView.as_view(), name="community_chat_socials_image"),
    path("admin/socials/uploads/complete/", SocialsUploadCompleteView.as_view(),
         name="community_chat_socials_upload_complete"),
    path("admin/socials/<slug:post_id>/move/", SocialsMoveView.as_view(), name="community_chat_socials_move"),
    path("admin/socials/<slug:post_id>/cancel/", SocialsCancelView.as_view(), name="community_chat_socials_cancel"),
    path("admin/team/", AdminTeamView.as_view(), name="community_chat_admin_team"),
    path("admin/team/search/", AdminTeamSearchView.as_view(), name="community_chat_admin_team_search"),
    path("admin/team/<int:member_id>/", AdminTeamMemberView.as_view(), name="community_chat_admin_team_member"),
    path("admin/team/digests/<uuid:account_id>/", AdminTeamDigestView.as_view(), name="community_chat_admin_team_digest"),
    path("admin/badges/proposals/", AdminBadgeProposalsView.as_view(), name="community_chat_admin_badge_proposals"),
    path("admin/badges/proposals/<uuid:proposal_id>/", AdminBadgeProposalView.as_view(), name="community_chat_admin_badge_proposal"),
    path("admin/badges/recent/", AdminRecentBadgesView.as_view(), name="community_chat_admin_badges_recent"),
    path("home/", CommunityHomeView.as_view(), name="community_chat_home"),
    path("coworking/today/", CoworkingTodayView.as_view(), name="community_chat_coworking_today"),
    path("meeting-rooms/rooms/", MeetingRoomListView.as_view(), name="community_chat_meeting_room_list"),
    path("meeting-rooms/availability/", MeetingRoomAvailabilityView.as_view(), name="community_chat_meeting_room_availability"),
    path("meeting-rooms/book/", MeetingRoomBookView.as_view(), name="community_chat_meeting_room_book"),
    path("meeting-rooms/my-bookings/", MyMeetingRoomBookingsView.as_view(), name="community_chat_meeting_room_my_bookings"),
    path("meeting-rooms/cancel/", MeetingRoomCancelView.as_view(), name="community_chat_meeting_room_cancel"),
    path("slack/emoji/", SlackEmojiDirectoryView.as_view(), name="community_chat_slack_emoji"),
    path("slack/delivery/", SlackDeliveryView.as_view(), name="community_chat_slack_delivery"),
    path("slack/message/", SlackMessageActionView.as_view(), name="community_chat_slack_message"),
    path("slack/", SlackDmMirrorView.as_view(), name="community_chat_slack"),
    path("slack/conversations/", SlackOwnerConversationView.as_view(), name="community_chat_slack_conversations"),
    path("slack/conversations/open/", SlackOwnerConversationOpenView.as_view(), name="community_chat_slack_conversation_open"),
    path(
        "slack/users/",
        SlackUserDirectoryView.as_view(),
        name="community_chat_slack_users",
    ),
    path(
        "slack/users/membership/",
        SlackMentionMembershipView.as_view(),
        name="community_chat_slack_users_membership",
    ),
    path(
        "mentions/directory/",
        SlackMentionDirectoryView.as_view(),
        name="community_chat_mention_directory",
    ),
    path(
        "slack/dms/",
        SlackDmStartView.as_view(),
        name="community_chat_slack_dms",
    ),
    path("slack/agents/", SlackAgentBotsView.as_view(), name="community_chat_slack_agents"),
    path("coding/jwks/", CodingJwksView.as_view(), name="community_chat_coding_jwks"),
    path(
        "coding/entitlement/",
        CodingEntitlementView.as_view(),
        name="community_chat_coding_entitlement",
    ),
    path(
        "coding/turns/",
        CodingTurnCreateView.as_view(),
        name="community_chat_coding_turn_create",
    ),
    path(
        "coding/turns/<uuid:turn_id>/ticket/refresh/",
        CodingTurnTicketRefreshView.as_view(),
        name="community_chat_coding_turn_ticket_refresh",
    ),
    path(
        "coding/turns/<uuid:turn_id>/finalize/",
        CodingTurnFinalizeView.as_view(),
        name="community_chat_coding_turn_finalize",
    ),
    path("auth/session/entry/", member_entry_status, name="community_chat_member_entry_status"),
    path("account/", AccountView.as_view(), name="community_chat_account"),
    path("account/roo-points-mute/", RooPointsMuteView.as_view(), name="community_chat_roo_points_mute"),
    path("account/theme-adoptions/", ThemeAdoptionView.as_view(), name="community_chat_theme_adoption"),
    path("channel-sections/", ChannelSectionsView.as_view(), name="community_chat_channel_sections"),
    path("slack-channels/", SlackChannelsView.as_view(), name="community_chat_slack_channels"),
    path("slack-channels/archive/", SlackChannelArchiveView.as_view(), name="community_chat_slack_channel_archive"),
    path(
        "slack-channels/<str:slack_channel_id>/",
        SlackChannelStatusView.as_view(),
        name="community_chat_slack_channel_status",
    ),
    path("account/devices/", AccountDevicesView.as_view(), name="community_chat_account_devices"),
    path("account/devices/<uuid:device_id>/", AccountDeviceView.as_view(), name="community_chat_account_device"),
    path(
        "upcoming-events/",
        UpcomingEventsView.as_view(),
        name="community_chat_upcoming_events",
    ),
    path(
        "profiles/batch/",
        PublicProfileBatchView.as_view(),
        name="community_chat_public_profiles_batch",
    ),
    path("link-preview/", LinkPreviewView.as_view(), name="community_chat_link_preview"),
    path(
        "link-preview/image/",
        LinkPreviewImageView.as_view(),
        name="community_chat_link_preview_image",
    ),
    path(
        "link-preview/file/",
        LinkPreviewFileView.as_view(),
        name="community_chat_link_preview_file",
    ),
    path(
        "link-preview/file/stream/",
        link_preview_file_stream,
        name="community_chat_link_preview_file_stream",
    ),
    path("auth/session/refresh/", AccountSessionRefreshView.as_view(), name="community_chat_session_refresh"),
    path("auth/session/logout/", AccountSessionLogoutView.as_view(), name="community_chat_session_logout"),
    path("auth/email-code/face/", face_page, name="chat_face_page"),
    path("auth/email-code/face/step/", face_step, name="chat_face_step"),
    path("auth/email-code/turnstile/", email_code_widget, name="community_chat_email_code_turnstile"),
    path("auth/email-code/request/", EmailCodeRequestView.as_view(), name="community_chat_email_code_request"),
    path("auth/email-code/verify/", EmailCodeVerifyView.as_view(), name="community_chat_email_code_verify"),
    path("auth/password/", PasswordAuthView.as_view(), name="community_chat_password_auth"),
    path("auth/device/start/", DeviceAuthStartView.as_view(), name="community_chat_auth_start"),
    path(
        "auth/device/authorize/",
        DeviceAuthAuthorizeView.as_view(),
        name="community_chat_auth_authorize",
    ),
    path(
        "auth/device/exchange/",
        DeviceAuthExchangeView.as_view(),
        name="community_chat_auth_exchange",
    ),
    path(
        "auth/device/renew/",
        DeviceAuthRenewView.as_view(),
        name="community_chat_auth_renew",
    ),
    path("session/", SessionView.as_view(), name="community_chat_session"),
    path("client-events/", ClientEventsView.as_view(), name="community_chat_client_events"),
    path("desktop/heartbeat/", DesktopHeartbeatView.as_view(), name="community_chat_desktop_heartbeat"),
    path(
        "messages/moderate-delete/",
        ModerateMessageDeleteView.as_view(),
        name="community_chat_moderate_delete",
    ),
    path(
        "messages/delete-slack-origin/",
        SlackOriginMessageDeleteView.as_view(),
        name="community_chat_delete_slack_origin",
    ),
    path("bootstrap/challenge/", ChallengeView.as_view(), name="community_chat_challenge"),
    path("bootstrap/invite/", InviteView.as_view(), name="community_chat_invite"),
    path("bootstrap/confirm/", ConfirmView.as_view(), name="community_chat_confirm"),
    path("devices/<str:public_key>/", DeviceView.as_view(), name="community_chat_device"),
    # The tokenmaxer reporter builds "{apiBase}/api/ingest" by plain string
    # concatenation, so these two paths must match literally — no trailing
    # slash, or APPEND_SLASH would 301 the POST and the reporter would record
    # a silent failure.
    path("usage/api/ingest", TokenUsageIngestView.as_view(), name="token_usage_ingest"),
    path("usage/api/history", TokenUsageHistoryView.as_view(), name="token_usage_history"),
    path("usage/token/", TokenUsageTokenView.as_view(), name="token_usage_token"),
    path(
        "usage/leaderboard/",
        TokenUsageLeaderboardView.as_view(),
        name="token_usage_leaderboard",
    ),
]

# P2 (IF-P2-25): the staff console routes, next to admin/access/. Each answers
# 404 until the staff console package ships its views.
from content_factory.lazy_views import lazy_view  # noqa: E402

_admin_access = next(index for index, pattern in enumerate(urlpatterns) if str(pattern.pattern) == "admin/access/")
urlpatterns[_admin_access + 1:_admin_access + 1] = [
    path(route, lazy_view("community_chat.staff_console_views", view)) for route, view in (
        ("admin/startups/", "StartupListView"),
        ("admin/startups/funnel/", "FounderFunnelView"),
        ("admin/startups/health/", "FounderHealthView"),
        ("admin/startups/<int:organization_id>/", "StartupDetailView"),
        ("admin/startups/<int:organization_id>/actions/", "StartupActionView"),
        ("admin/alerts/", "AlertListView"),
        ("admin/alerts/<str:alert_id>/ack/", "AlertAckView"),
    )
]


urlpatterns[_admin_access + 1:_admin_access + 1] = [
    path(route, lazy_view("community_chat.startup_portfolio_views", view)) for route, view in (
        ("admin/startups/security/", "SecurityScansView"),
        ("admin/startups/portfolio/", "ListView"),
        ("admin/startups/portfolio/trends/", "TrendsView"),
        ("admin/startups/portfolio/reminders/preview/", "ReminderPreviewView"),
        ("admin/startups/portfolio/reminders/confirm/", "ReminderConfirmView"),
        ("admin/startups/portfolio/reminders/<uuid:batch>/", "ReminderStatusView"),
        ("admin/startups/<int:organization_id>/portfolio/", "DetailView"),
        ("admin/startups/<int:organization_id>/timeline/", "TimelineView"),
        ("admin/startups/<int:organization_id>/follow-up/", "FollowUpView"),
        ("admin/startups/<int:organization_id>/interactions/", "InteractionView"),
    )
]
