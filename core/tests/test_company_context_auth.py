"""Database-free auth boundary tests; all user lookups use synthetic records."""
import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from django.core import signing
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings

from core import company_context_auth as auth


@override_settings(DEBUG=True, COMPANY_CONTEXT_CLIENT_ID='company-context',
                   COMPANY_CONTEXT_REDIRECT_URI='https://context.test/auth/callback')
class CompanyContextAuthTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user = SimpleNamespace(pk=7, email='admin@example.test', is_authenticated=True,
                                    is_active=True, is_superuser=True,
                                    get_session_auth_hash=lambda: 'current-auth-version',
                                    full_name='Test Administrator')
        self.model = Mock()
        self.model.objects.filter.return_value.first.return_value = self.user
        self.lookup = patch.object(auth, 'get_user_model', return_value=self.model)
        self.lookup.start()
        self.addCleanup(self.lookup.stop)
        self.verifier = 'v' * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip('=')
        self.params = {'client_id': 'company-context', 'redirect_uri': 'https://context.test/auth/callback',
                       'response_type': 'code', 'state': 's' * 43, 'code_challenge': challenge,
                       'code_challenge_method': 'S256'}

    def authorize(self, **overrides):
        request = self.factory.get(auth.PREFIX + 'authorize/', {**self.params, **overrides})
        request.user = self.user
        return auth.authorize(request)

    def code(self):
        response = self.authorize()
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlsplit(response['Location']).query)['code'][0]

    def exchange(self, code, **overrides):
        return auth.token(self.factory.post(auth.PREFIX + 'token/', {
            'grant_type': 'authorization_code', 'client_id': 'company-context',
            'redirect_uri': self.params['redirect_uri'], 'code': code,
            'code_verifier': self.verifier, **overrides}))

    def identity(self, token):
        return auth.userinfo(self.factory.get(auth.PREFIX + 'userinfo/', HTTP_AUTHORIZATION='Bearer ' + token))

    def test_complete_exchange_and_current_admin_identity(self):
        response = self.exchange(self.code())
        self.assertEqual(response.status_code, 200)
        packet = json.loads(response.content)
        self.assertEqual(packet['expires_in'], 900)
        identity = self.identity(packet['access_token'])
        self.assertEqual(json.loads(identity.content), {'id': '7', 'name': 'Test Administrator', 'is_admin': True})
        self.assertEqual(identity['Cache-Control'], 'no-store')
        self.assertEqual(self.identity('generic-jwt-or-chat-token').status_code, 401)

    def test_existing_django_login_is_used_and_redirects_are_registered(self):
        self.user.is_authenticated = False
        response = self.authorize()
        self.assertTrue(response['Location'].startswith('/admin/login/?next='))
        self.assertEqual(self.authorize(redirect_uri='https://evil.test/auth/callback').status_code, 400)
        self.assertEqual(self.authorize(client_id='other').status_code, 400)
        self.assertEqual(self.authorize(state='short').status_code, 400)
        self.assertEqual(self.authorize(code_challenge_method='plain').status_code, 400)

    def test_code_requires_pkce_and_is_single_use(self):
        code = self.code()
        self.assertEqual(self.exchange(code, code_verifier='w' * 43).status_code, 400)
        self.assertEqual(self.exchange(code).status_code, 200)
        self.assertEqual(self.exchange(code).status_code, 400)
        self.assertEqual(self.exchange(code, redirect_uri='https://other.test/auth/callback').status_code, 400)

    def test_codes_and_tokens_expire_and_are_not_interchangeable(self):
        with patch('django.core.signing.time.time', return_value=1000):
            code = self.code()
            token = json.loads(self.exchange(code).content)['access_token']
        self.assertEqual(self.exchange(code).status_code, 400)
        self.assertEqual(self.identity(token).status_code, 401)
        self.assertEqual(self.identity(self.code()).status_code, 401)

    def test_revocation_and_admin_changes_are_checked_each_time(self):
        token = json.loads(self.exchange(self.code()).content)['access_token']
        self.user.is_superuser = False
        self.assertEqual(self.authorize().status_code, 403)
        self.assertEqual(self.identity(token).status_code, 401)
        self.user.is_superuser = True
        self.user.is_active = False
        self.assertEqual(self.identity(token).status_code, 401)
        self.user.is_active = True
        self.user.get_session_auth_hash = lambda: 'new-auth-version'
        self.assertEqual(self.identity(token).status_code, 401)

    def test_cache_failure_fails_closed_without_details(self):
        with patch.object(auth.cache, 'add', side_effect=RuntimeError('sensitive')):
            response = self.authorize()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('sensitive', response.content.decode())

    def test_repeated_parameters_and_wrong_audience_fail_closed(self):
        request = self.factory.get(auth.PREFIX + 'authorize/', {**self.params, 'state': ['s' * 43, 't' * 43]})
        request.user = self.user
        self.assertEqual(auth.authorize(request).status_code, 400)
        wrong = signing.dumps({'uid': '7', 'session_hash': 'current-auth-version',
                               'aud': 'other-service', 'client_id': 'company-context'}, salt=auth.ACCESS_SALT)
        self.assertEqual(self.identity(wrong).status_code, 401)

    @override_settings(COMPANY_CONTEXT_REDIRECT_URI='http://public.test/auth/callback')
    def test_insecure_public_callback_is_rejected(self):
        self.assertEqual(self.authorize().status_code, 503)

    @override_settings(DEBUG=False)
    def test_production_rejects_per_process_cache(self):
        self.assertEqual(self.authorize().status_code, 503)
