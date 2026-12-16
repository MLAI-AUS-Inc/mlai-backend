"""Unified login screens, authorization consent and current identity."""
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from django.contrib.auth.views import LoginView, LogoutView
from django.http import JsonResponse
from django.views import View
from oauth2_provider.views import AuthorizationView
from oauth2_provider.views.mixins import OAuthLibMixin
from oauth2_provider.settings import oauth2_settings

from .constants import PREFIX


class UnifiedLoginView(LoginView):
    template_name = 'unified_auth/login.html'
    next_page = PREFIX + 'login/'

    def post(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return UnifiedUserInfoView.reply({'error': 'sign_out_required'}, 403)
        from .throttles import UnifiedLoginRateThrottle
        try:
            if not UnifiedLoginRateThrottle().allow_request(request, self):
                return UnifiedUserInfoView.reply({'error': 'rate_limited'}, 429)
        except Exception:
            return UnifiedUserInfoView.reply({'error': 'login_unavailable'}, 503)
        return super().post(request, *args, **kwargs)

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'same-origin'
        response['X-Frame-Options'] = 'DENY'
        return response


class UnifiedLogoutView(LogoutView):
    next_page = PREFIX + 'login/'


class UnifiedAuthorizationView(AuthorizationView):
    login_url = PREFIX + 'login/'

    def redirect(self, redirect_to, application):
        # DOT 3.4.1 adds iss to successful responses but omits it from some
        # error redirects. RFC 9207 requires it on both. Validate the callback
        # with DOT before amending the response it accepted.
        response = super().redirect(redirect_to, application)
        parts = urlsplit(response['Location'])
        query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                 if key != 'iss']
        query.append(('iss', oauth2_settings.OIDC_ISS_ENDPOINT))
        response['Location'] = urlunsplit(parts._replace(query=urlencode(query)))
        return response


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
