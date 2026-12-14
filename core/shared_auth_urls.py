from django.urls import include, path
from oauth2_provider.views import RevokeTokenView, TokenView
from . import shared_auth as views

provider = [
    path('authorize/', views.SharedAuthorizationView.as_view(), name='authorize'),
    path('token/', TokenView.as_view(), name='token'),
    path('revoke_token/', RevokeTokenView.as_view(), name='revoke-token'),
    path('userinfo/', views.SharedUserInfoView.as_view(), name='user-info'),
]
urlpatterns = [
    path('login/', views.SharedLoginView.as_view(), name='mlai_shared_login'),
    path('logout/', views.SharedLogoutView.as_view(), name='mlai_shared_logout'),
    path('', include((provider, 'oauth2_provider'), namespace='oauth2_provider')),
]
