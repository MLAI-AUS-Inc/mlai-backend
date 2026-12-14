"""Unified MLAI sign-in, with OAuth protocol and token storage owned by DOT."""
from urllib.parse import urlsplit

from django.contrib.auth.views import LoginView, LogoutView
from django.http import JsonResponse
from django.views import View
from oauthlib.oauth2 import InvalidGrantError
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.views import AuthorizationView
from oauth2_provider.views.mixins import OAuthLibMixin

PREFIX = '/api/v1/auth/'


def valid_redirect(uri):
    if not isinstance(uri, str) or len(uri) > 2048 or any(ord(char) < 33 for char in uri):
        return False
    try:
        parsed = urlsplit(uri)
        return bool(parsed.hostname and not parsed.username and not parsed.password
                    and not parsed.query and not parsed.fragment and
                    (parsed.scheme == 'https' or (parsed.scheme == 'http' and
                     parsed.hostname in {'localhost', '127.0.0.1', '::1'})))
    except ValueError:
        return False


class UnifiedOAuthValidator(OAuth2Validator):
    """Project policy only; DOT owns protocol, PKCE, replay and token lifecycle."""
    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        return valid_redirect(redirect_uri) and super().validate_redirect_uri(
            client_id, redirect_uri, request, *args, **kwargs)

    def get_default_redirect_uri(self, client_id, request, *args, **kwargs):
        uri = super().get_default_redirect_uri(client_id, request, *args, **kwargs)
        return uri if valid_redirect(uri) else None

    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        return grant_type in {'authorization_code', 'refresh_token'} and super().validate_grant_type(
            client_id, grant_type, client, request, *args, **kwargs)

    def validate_response_type(self, client_id, response_type, client, request, *args, **kwargs):
        return response_type == 'code' and super().validate_response_type(
            client_id, response_type, client, request, *args, **kwargs)

    def validate_bearer_token(self, token, scopes, request):
        return (super().validate_bearer_token(token, scopes, request)
                and request.user is not None and request.user.is_active)

    def save_bearer_token(self, token, request, *args, **kwargs):
        # Account updates use a user-first lock. Token issuance uses the same
        # fence so a password change/ban cannot race revocation and mint again.
        from django.contrib.auth import get_user_model
        from django.db import transaction
        with transaction.atomic():
            current = get_user_model().objects.select_for_update().get(pk=request.user.pk)
            if (not current.is_active or
                    current.get_session_auth_hash() != request.user.get_session_auth_hash()):
                raise InvalidGrantError(description='Account authorization changed.')
            request.user = current
            return super().save_bearer_token(token, request, *args, **kwargs)


class UnifiedLoginView(LoginView):
    template_name = 'core/unified_login.html'
    next_page = PREFIX + 'login/'

    def post(self, request, *args, **kwargs):
        from .throttles import AuthEndpointRateThrottle
        try:
            if not AuthEndpointRateThrottle().allow_request(request, self):
                return UnifiedUserInfoView.reply({'error': 'rate_limited'}, 429)
        except Exception:
            return UnifiedUserInfoView.reply({'error': 'login_unavailable'}, 503)
        return super().post(request, *args, **kwargs)

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'no-referrer'
        response['X-Frame-Options'] = 'DENY'
        return response


class UnifiedLogoutView(LogoutView):
    next_page = PREFIX + 'login/'


class UnifiedAuthorizationView(AuthorizationView):
    login_url = PREFIX + 'login/'


class UnifiedUserInfoView(OAuthLibMixin, View):
    """Live identity claims; each resource enforces its own access policy."""
    def get_scopes(self):
        return ['profile']

    def get(self, request):
        try:
            # Accept explicit Bearer credentials only; not JWT/Chat/Django cookies.
            header = request.headers.get('Authorization', '')
            if not header.startswith('Bearer ') or len(header) > 4096:
                return self.reply({'error': 'invalid_token'}, 401)
            valid, oauth_request = self.verify_request(request)
            if not valid or not oauth_request.user or not oauth_request.user.is_active:
                return self.reply({'error': 'invalid_token'}, 401)
            user, application = oauth_request.user, oauth_request.client
            name = getattr(user, 'full_name', None) or (user.get_full_name() if hasattr(user, 'get_full_name') else '') or user.email
            return self.reply({'id': str(user.pk), 'name': name,
                               'is_superuser': bool(user.is_superuser),
                               'client_id': application.client_id,
                               'audience': application.client_id, 'scope': 'profile'})
        except Exception:
            return self.reply({'error': 'login_unavailable'}, 503)

    @staticmethod
    def reply(data, status=200):
        response = JsonResponse(data, status=status)
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'no-referrer'
        if status == 401:
            response['WWW-Authenticate'] = 'Bearer'
        return response
