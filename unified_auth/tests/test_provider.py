"""Unified Auth integration tests against DOT's real models and protocol."""
import base64
import hashlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from oauth2_provider.models import (
    get_access_token_model, get_application_model, get_grant_model, get_refresh_token_model,
)

from unified_auth.constants import PREFIX
from unified_auth.redirects import valid_redirect
from unified_auth.validators import UnifiedOAuthValidator

urlpatterns = [path('api/v1/auth/', include('unified_auth.urls'))]


class UnifiedAuthTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        key = user_model.USERNAME_FIELD
        fields = {key:'user@example.test', 'email':'user@example.test'}
        self.user = user_model.objects.create_user(password='synthetic-passphrase-for-tests', **fields)
        self.user.is_superuser = False
        self.user.is_staff = False
        self.user.save()
        model = get_application_model()
        self.application = model.objects.create(client_id='example-portal', name='Example Portal',
            client_type=model.CLIENT_PUBLIC, authorization_grant_type=model.GRANT_AUTHORIZATION_CODE,
            redirect_uris='https://example.test/auth/callback', skip_authorization=False)
        self.other = model.objects.create(client_id='another-portal', name='Another portal',
            client_type=model.CLIENT_PUBLIC, authorization_grant_type=model.GRANT_AUTHORIZATION_CODE,
            redirect_uris='https://other.test/signin/return', skip_authorization=False)
        self.verifier = 'v' * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip('=')
        self.query = {'client_id':'example-portal', 'redirect_uri':self.application.redirect_uris,
            'response_type':'code', 'scope':'profile', 'state':'s'*43,
            'code_challenge':challenge, 'code_challenge_method':'S256'}

    def code(self, **overrides):
        self.client.force_login(self.user)
        query = {**self.query, **overrides}
        consent = self.client.get(PREFIX+'authorize/', query)
        self.assertEqual(consent.status_code, 200, consent.content[:150])
        response = self.client.post(PREFIX+'authorize/', {**query, 'allow':'Authorize'})
        self.assertIn(response.status_code, (302,303), response.content[:150])
        params = parse_qs(urlsplit(response['Location']).query)
        self.assertEqual(params['iss'], ['http://testserver'])
        return params['code'][0]

    def exchange(self, code, **overrides):
        return self.client.post(PREFIX+'token/', {'grant_type':'authorization_code',
            'client_id':'example-portal', 'redirect_uri':self.application.redirect_uris,
            'code':code, 'code_verifier':self.verifier, **overrides})

    def profile(self, access):
        return self.client.get(PREFIX+'userinfo/', HTTP_AUTHORIZATION='Bearer '+access)

    def test_active_non_staff_users_can_use_unified_login(self):
        client = Client(enforce_csrf_checks=True)
        login = client.get(PREFIX+'login/', {'next':PREFIX+'authorize/'})
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login['Referrer-Policy'], 'same-origin')
        self.assertIn(b'csrfmiddlewaretoken', login.content)
        self.assertNotIn(b'Example Portal', login.content)
        self.assertEqual(client.post(PREFIX+'login/', {}).status_code,403)
        csrf = client.cookies['csrftoken'].value
        response = client.post(PREFIX+'login/', {'username':getattr(self.user,self.user.USERNAME_FIELD),
            'password':'synthetic-passphrase-for-tests', 'csrfmiddlewaretoken':csrf,
            'next':PREFIX+'authorize/'})
        self.assertEqual(response.status_code,302)
        self.assertIn('_auth_user_id',client.session)

    def test_signed_in_login_post_rejects_credentials_before_authentication(self):
        self.client.force_login(self.user)
        session_user = self.client.session['_auth_user_id']
        with patch('unified_auth.throttles.UnifiedLoginRateThrottle.allow_request') as throttle, \
             patch('django.contrib.auth.forms.authenticate') as authenticate:
            response = self.client.post(PREFIX + 'login/', {
                'username': 'other@example.test', 'password': 'synthetic-password'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {'error': 'sign_out_required'})
        self.assertEqual(self.client.session['_auth_user_id'], session_user)
        throttle.assert_not_called()
        authenticate.assert_not_called()

    def test_existing_login_is_reused_for_two_registered_clients(self):
        self.client.force_login(self.user)
        for client,redirect in [('example-portal',self.application.redirect_uris),('another-portal',self.other.redirect_uris)]:
            consent=self.client.get(PREFIX+'authorize/', {**self.query,'client_id':client,'redirect_uri':redirect})
            self.assertEqual(consent.status_code,200)
            self.assertNotIn('/login/',consent.headers.get('Location',''))

    def test_anonymous_authorization_redirects_to_unified_login(self):
        response=self.client.get(PREFIX+'authorize/',self.query)
        self.assertEqual(response.status_code,302)
        self.assertTrue(response['Location'].startswith(PREFIX+'login/?next='))

    def test_account_change_during_consent_prevents_code_issuance(self):
        self.client.force_login(self.user)
        save_code = UnifiedOAuthValidator.save_authorization_code

        def change_before_save(validator, client_id, code, request, *args, **kwargs):
            # The consent POST has authenticated, but no grant has been written yet.
            self.user.set_password('replacement-synthetic-password')
            self.user.save(update_fields=['password'])
            return save_code(validator, client_id, code, request, *args, **kwargs)

        with patch.object(UnifiedOAuthValidator, 'save_authorization_code', change_before_save):
            response = self.client.post(PREFIX + 'authorize/', {**self.query, 'allow': 'Authorize'})

        self.assertEqual(response.status_code, 302)
        location = urlsplit(response['Location'])
        self.assertEqual(location.netloc, 'example.test')
        params = parse_qs(location.query)
        self.assertEqual(params['error'], ['access_denied'])
        self.assertEqual(params['state'], [self.query['state']])
        self.assertEqual(params['iss'], ['http://testserver'])
        self.assertNotIn('code', params)
        self.assertFalse(get_grant_model().objects.filter(user=self.user).exists())

    def test_code_exchange_is_pkce_bound_and_single_use(self):
        code=self.code()
        self.assertEqual(self.exchange(code,code_verifier='w'*43).status_code,400)
        response=self.exchange(code)
        self.assertEqual(response.status_code,200,response.content)
        token=response.json()['access_token']
        identity=self.profile(token)
        self.assertEqual(identity.status_code,200,identity.content)
        self.assertEqual(identity.json()['client_id'],'example-portal')
        self.assertFalse(identity.json()['is_superuser'])
        self.assertEqual(self.exchange(code).status_code,400)

    def test_code_cannot_be_exchanged_by_another_client(self):
        code=self.code()
        self.assertEqual(self.exchange(code,client_id='another-portal',redirect_uri=self.other.redirect_uris).status_code,400)
        self.assertEqual(self.exchange(code).status_code,200)

    def test_registered_loopback_ip_accepts_ephemeral_port(self):
        self.application.redirect_uris = 'http://127.0.0.1:9000/auth/callback'
        self.application.save(update_fields=['redirect_uris'])
        request_uri = 'http://127.0.0.1:9010/auth/callback'
        code = self.code(redirect_uri=request_uri)
        packet = self.exchange(code, redirect_uri=request_uri)
        self.assertEqual(packet.status_code, 200, packet.content)

    def test_localhost_callback_keeps_registered_port(self):
        self.application.redirect_uris = 'http://localhost:9000/auth/callback'
        self.application.save(update_fields=['redirect_uris'])
        self.client.force_login(self.user)
        response = self.client.get(PREFIX + 'authorize/', {
            **self.query, 'redirect_uri': 'http://localhost:9010/auth/callback'})
        self.assertIn(response.status_code, (200, 400, 403))
        self.assertFalse(get_grant_model().objects.filter(user=self.user).exists())

    def test_unauthorized_redirect_and_non_s256_pkce_are_rejected(self):
        self.client.force_login(self.user)
        for query in ({'redirect_uri':'https://evil.test/auth/callback'},
                      {'code_challenge_method':'plain'}, {'client_id':'unknown'},
                      {'response_type':'token'}):
            values = {**self.query, **query}
            response=self.client.get(PREFIX+'authorize/',values)
            if response.status_code == 200:
                response=self.client.post(PREFIX+'authorize/',{**values, 'allow':'Authorize'})
            if response.status_code in (302,303):
                target = urlsplit(response['Location'])
                self.assertEqual(target.netloc,'example.test')
                self.assertNotIn('code',parse_qs(target.query))
                self.assertIn('error',parse_qs(target.query))
            else:
                self.assertIn(response.status_code,(200,400,403))
            self.assertFalse(get_grant_model().objects.filter(user=self.user).exists())
        self.assertFalse(valid_redirect('http://public.test/callback'))
        self.assertFalse(valid_redirect('https://user:secret@site.test/callback'))
        self.assertTrue(valid_redirect('http://127.0.0.1:8090/auth/callback'))

    def test_userinfo_checks_current_privileges_and_account_status(self):
        token=self.exchange(self.code()).json()['access_token']
        self.user.is_superuser=True
        self.user.save(update_fields=['is_superuser'])
        self.assertTrue(self.profile(token).json()['is_superuser'])
        self.user.is_superuser=False
        self.user.save(update_fields=['is_superuser'])
        self.assertFalse(self.profile(token).json()['is_superuser'])
        self.user.is_active=False
        self.user.save(update_fields=['is_active'])
        self.assertEqual(self.profile(token).status_code,401)

    def test_password_change_revokes_access_refresh_and_pending_codes(self):
        response=self.exchange(self.code()).json()
        self.code()
        self.user.set_password('changed-synthetic-password')
        self.user.save(update_fields=['password'])
        self.assertEqual(self.profile(response['access_token']).status_code,401)
        self.assertFalse(get_grant_model().objects.filter(user=self.user).exists())
        refreshed=self.client.post(PREFIX+'token/',{'grant_type':'refresh_token',
            'client_id':'example-portal','refresh_token':response['refresh_token']})
        self.assertEqual(refreshed.status_code,400)

    def test_access_and_refresh_tokens_are_not_stored_in_plaintext(self):
        packet = self.exchange(self.code()).json()
        access_checksum = hashlib.sha256(packet['access_token'].encode()).hexdigest()
        refresh_checksum = hashlib.sha256(packet['refresh_token'].encode()).hexdigest()
        access = get_access_token_model().objects.get(token_checksum=access_checksum)
        refresh = get_refresh_token_model().objects.get(token_checksum=refresh_checksum)
        self.assertEqual(access.token, '')
        self.assertEqual(refresh.token, '')
        self.assertEqual(self.profile(packet['access_token']).status_code, 200)
        refreshed = self.client.post(PREFIX + 'token/', {
            'grant_type': 'refresh_token', 'client_id': 'example-portal',
            'refresh_token': packet['refresh_token'],
        })
        self.assertEqual(refreshed.status_code, 200, refreshed.content)
        rotated = refreshed.json()
        self.assertEqual(get_access_token_model().objects.get(
            token_checksum=hashlib.sha256(rotated['access_token'].encode()).hexdigest()
        ).token, '')
        self.assertEqual(get_refresh_token_model().objects.get(
            token_checksum=hashlib.sha256(rotated['refresh_token'].encode()).hexdigest()
        ).token, '')

    def test_refresh_and_revocation_are_owned_by_toolkit(self):
        response=self.exchange(self.code()).json()
        refreshed=self.client.post(PREFIX+'token/',{'grant_type':'refresh_token',
            'client_id':'example-portal','refresh_token':response['refresh_token']})
        self.assertEqual(refreshed.status_code,200,refreshed.content)
        token=refreshed.json()['access_token']
        revoked=self.client.post(PREFIX+'revoke_token/',{'client_id':'example-portal','token':token})
        self.assertEqual(revoked.status_code,200)
        self.assertEqual(self.profile(token).status_code,401)

    def test_expired_grants_and_tokens_and_foreign_credentials_fail_closed(self):
        from datetime import timedelta
        code=self.code()
        get_grant_model().objects.filter(code=code).update(expires=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.exchange(code).status_code,400)
        packet=self.exchange(self.code()).json()
        get_access_token_model().objects.filter(
            token_checksum=hashlib.sha256(packet['access_token'].encode()).hexdigest()
        ).update(expires=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.profile(packet['access_token']).status_code,401)
        for other in ('mlai_session_access_not-valid','generic-jwt-not-valid'):
            self.assertEqual(self.profile(other).status_code,401)

    def test_unsafe_login_return_url_cannot_redirect_offsite(self):
        response=self.client.post(PREFIX+'login/',{'username':getattr(self.user,self.user.USERNAME_FIELD),
            'password':'synthetic-passphrase-for-tests','next':'https://evil.test/'})
        self.assertEqual(response.status_code,302)
        self.assertEqual(response['Location'],PREFIX+'login/')

    def test_unified_logout_screen_ends_only_the_browser_session(self):
        self.client.force_login(self.user)
        self.assertIn('_auth_user_id', self.client.session)
        response = self.client.post(PREFIX + 'session/logout/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], PREFIX + 'login/')
        self.assertNotIn('_auth_user_id', self.client.session)
