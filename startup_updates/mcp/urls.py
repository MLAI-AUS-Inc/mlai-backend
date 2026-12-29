from django.urls import path
from . import muse_signin, views

urlpatterns = [
    path(".well-known/openai-apps-challenge", views.DomainVerificationView.as_view(), name="valley_mcp_domain_verification"),
    path("mcp/socials", views.SocialsMcpView.as_view(), name="mlai_socials_mcp"),
    path(".well-known/oauth-protected-resource/mcp/socials", views.SocialsResourceMetadataView.as_view()),
    path("mcp/mlai", views.MlaiMcpView.as_view(), name="mlai_mcp"),
    path(".well-known/oauth-protected-resource/mcp/mlai", views.MlaiResourceMetadataView.as_view()),
    path("mcp/valley", views.McpView.as_view(), name="valley_mcp"),
    path(".well-known/oauth-protected-resource/mcp/valley", views.ResourceMetadataView.as_view()),
    path(".well-known/oauth-protected-resource", views.ResourceMetadataView.as_view()),
    path(".well-known/oauth-authorization-server", views.AuthorizationMetadataView.as_view()),
    path("mcp/oauth/register", views.RegisterView.as_view()),
    path("mcp/oauth/authorize", views.AuthorizeView.as_view()),
    path("mcp/oauth/muse-review", muse_signin.submit),
    path("mcp/oauth/token", views.TokenView.as_view()),
    path("mcp/oauth/revoke", views.RevokeView.as_view()),
]
