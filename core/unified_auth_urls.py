from django.urls import include, path
from oauth2_provider.views import RevokeTokenView, TokenView
from . import unified_auth as views

provider = [
    path('authorize/', views.UnifiedAuthorizationView.as_view(), name='authorize'),
    path('token/', TokenView.as_view(), name='token'),
    path('revoke_token/', RevokeTokenView.as_view(), name='revoke-token'),
    path('userinfo/', views.UnifiedUserInfoView.as_view(), name='user-info'),
]
urlpatterns = [
    path('login/', views.UnifiedLoginView.as_view(), name='mlai_unified_login'),
    path('logout/', views.UnifiedLogoutView.as_view(), name='mlai_shared_logout'),
    path('', include((provider, 'oauth2_provider'), namespace='oauth2_provider')),
]
