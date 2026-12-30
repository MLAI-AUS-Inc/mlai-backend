"""Human setup and private classification only; providers use /mcp/mlai."""
from django.urls import path
from . import dot_link, dot_link_views, native_views, views
from .desktop_permit import DesktopPermitView

urlpatterns = [
    path("internal/dot-desktop/<uuid:installation_id>/permit/", DesktopPermitView.as_view()),
    path("apps/", native_views.NativeAppsView.as_view()),
    path("installations/", native_views.NativeInstallationsView.as_view()),
    path("enrollments/", native_views.NativeEnrollmentView.as_view()),
    path("enrollments/<uuid:enrollment_id>/", native_views.NativeEnrollmentDetailView.as_view()),
    path("enrollments/<uuid:enrollment_id>/confirm/", native_views.NativeEnrollmentConfirmView.as_view()),
    path("installations/<uuid:installation_id>/state/", native_views.NativeInstallationStateView.as_view()),
    path("installations/<uuid:installation_id>/revoke/", views.RevokeInstallationView.as_view()),
    path("installations/<uuid:installation_id>/picture/", native_views.NativeInstallationPictureView.as_view()),
    path("installations/<uuid:installation_id>/renew/", native_views.NativeInstallationRenewView.as_view()),
    path("installations/<uuid:installation_id>/link/", dot_link_views.OwnerDotLinkView.as_view()),
    path("installations/<uuid:installation_id>/link/inbox-key/", dot_link_views.OwnerInboxKeyView.as_view()),
    path("installations/<uuid:installation_id>/link/step/", dot_link_views.OwnerDotLinkStepView.as_view()),
    path("installations/<uuid:installation_id>/link/choose/", dot_link_views.OwnerBridgeChoiceView.as_view()),
    path("installations/<uuid:installation_id>/link/cancel/", dot_link_views.OwnerDotLinkCancelView.as_view()),
    path("installations/<uuid:installation_id>/link/profile/", dot_link_views.OwnerConnectedProfileView.as_view()),
    path("installations/<uuid:installation_id>/link/picture/", dot_link_views.OwnerDotPictureView.as_view()),
    path("installations/<uuid:installation_id>/link/authorize/", dot_link_views.DotAuthorizeView.as_view(),
         name="native-dot-link-authorize"),
    path("internal/dot-link/<uuid:installation_id>/readiness/",
         dot_link_views.DotBrokerView.as_view(operation=dot_link.publish_readiness)),
    path("internal/dot-link/<uuid:installation_id>/complete/", dot_link_views.DotBrokerView.as_view(operation=dot_link.complete)),
    path("admin/installations/", native_views.NativeAdminInstallationsView.as_view()),
    path("admin/installations/<uuid:installation_id>/activity/", native_views.NativeAdminActivityView.as_view()),
    path("admin/installations/<uuid:installation_id>/<str:action>/", native_views.NativeAdminInstallationActionView.as_view()),
    # Personal-context requests from desktop/web/iOS. Production mounts only this
    # module, so the route must live here, not only in agent_runtime/urls.py.
    path("installations/<uuid:installation_id>/mentions/", native_views.NativePersonalMentionView.as_view()),
    path("installations/<uuid:installation_id>/conversation/<uuid:channel_id>/",
         native_views.NativeConversationView.as_view()),
    path("installations/<uuid:installation_id>/conversation/<uuid:channel_id>/media/",
         native_views.NativeConversationMediaView.as_view()),
    path("internal/native/registry/<str:public_key>/", native_views.NativeRegistryView.as_view()),
]
