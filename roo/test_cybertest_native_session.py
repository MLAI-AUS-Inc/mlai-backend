"""Delegated Basic review credentials, using an isolated cache and synthetic sessions."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError

from community_chat.account_sessions import ACCESS_TOKEN_PREFIX
from . import cybertest_native_session as native
from . import cybertest_entry_views as entry
from . import cybertest_views as views
from .cybertest_personal import AuthorizePersonal


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class NativeSecurityTests(SimpleTestCase):
    def setUp(self):
        now = timezone.now()
        self.session = SimpleNamespace(
            pk=uuid4(), user_id=10, public_key='a' * 64, access_token_hash='h' * 64,
            client_id='mlai-chat-ios', revoked_at=None, access_expires_at=now + timedelta(hours=1),
            expires_at=now + timedelta(days=1), auth_version=2,
            user=SimpleNamespace(pk=10, auth_version=2, is_active=True),
        )
        self.company = str(uuid4())
        self.workspace = str(uuid4())
        self.mint = SimpleNamespace(
            community_chat_account_session=self.session, data={'company_id': self.company},
            headers={'Authorization': 'Bearer ' + ACCESS_TOKEN_PREFIX + 'synthetic'},
        )
        resolve = patch.object(native, '_identity', return_value={'user_id': '10', 'workspace_id': self.workspace})
        self.identity = resolve.start()
        self.addCleanup(resolve.stop)
        lookup = patch.object(native.CommunityChatAccountSession.objects, 'select_related')
        self.lookup = lookup.start().return_value.filter
        self.lookup.return_value.first.return_value = self.session
        self.addCleanup(lookup.stop)
        owner = patch.object(native, '_validate_device_owner')
        owner.start()
        self.addCleanup(owner.stop)
        self.addCleanup(cache.clear)

    def issue(self):
        result = native.issue_native_session(self.mint).data
        request = SimpleNamespace(
            COOKIES={native.COOKIE: result['token']},
            headers={'Origin': native.ORIGIN, 'X-MLAI-Public-Key': self.session.public_key},
        )
        return result, request

    def test_cookie_binds_parent_device_company_and_workspace(self):
        data, request = self.issue()
        self.assertEqual(data['expires_in'], 900)
        self.assertEqual(len(data['token']), 43)
        self.assertIsNone(cache.get(data['token']))
        self.assertEqual(native.NativeSecurityAuthentication().authenticate(request), (self.session.user, self.session))
        self.lookup.assert_called_once_with(pk=str(self.session.pk), user_id='10', public_key='a'*64,
                                            access_token_hash='h'*64, client_id__in=native._NATIVE_CLIENTS)
        self.identity.assert_called_with(self.session, self.company, provision=False)
        native.require_native_company(request, self.company)
        for other in (None, str(uuid4())):
            with self.subTest(other=other), self.assertRaises(PermissionDenied):
                native.require_native_company(request, other)

    def test_only_native_bearer_can_mint(self):
        for header, client in (('', 'mlai-chat-ios'), (self.mint.headers['Authorization'], 'mlai-chat-web')):
            self.mint.headers = {'Authorization': header}
            self.session.client_id = client
            with self.subTest(client=client), self.assertRaises(AuthenticationFailed):
                self.issue()
        self.assertFalse(self.identity.called)

    def test_malformed_mint_and_optional_signer_mismatch(self):
        for selection in ({}, {'company_id': 'bad'}, {'company_id': None, 'allow_other': True}):
            self.mint.data = selection
            with self.assertRaises(ValidationError):
                self.issue()
        self.mint.data = {'company_id': None}
        self.mint.headers['X-MLAI-Public-Key'] = 'b'*64
        with self.assertRaises(AuthenticationFailed):
            self.issue()

    def test_foreign_origin_missing_signer_mixed_credential_and_parent_revocation(self):
        _, request = self.issue()
        headers = request.headers.copy()
        for bad in ({}, {**headers, 'Origin': 'https://other.example'}, {**headers, 'Authorization': 'Bearer anything'},
                    {'Origin': native.ORIGIN}, {**headers, 'X-MLAI-Public-Key': 'b'*64}):
            request.headers = bad
            with self.subTest(headers=bad), self.assertRaises(AuthenticationFailed):
                native.NativeSecurityAuthentication().authenticate(request)
        request.headers = headers
        self.session.revoked_at = timezone.now()
        with self.assertRaises(AuthenticationFailed):
            native.NativeSecurityAuthentication().authenticate(request)
        self.session.revoked_at = None
        self.session.access_expires_at = timezone.now()
        with self.assertRaises(AuthenticationFailed):
            native.NativeSecurityAuthentication().authenticate(request)

    def test_expiry_and_changed_workspace(self):
        self.session.access_expires_at = timezone.now() + timedelta(seconds=50)
        data, request = self.issue()
        self.assertLessEqual(data['expires_in'], 50)
        self.identity.return_value = {'user_id': '10', 'workspace_id': str(uuid4())}
        with self.assertRaises(PermissionDenied):
            native.NativeSecurityAuthentication().authenticate(request)
        cache.clear()
        with self.assertRaises(AuthenticationFailed):
            native.NativeSecurityAuthentication().authenticate(request)

    def test_personal_and_company_checkout_require_stored_basic_scope(self):
        for company in (None, self.company):
            with self.subTest(company=company):
                self.mint.data = {'company_id': company}
                _, request = self.issue()
                native.NativeSecurityAuthentication().authenticate(request)
                native.require_native_company(request, company)
                binding = {'purchase': {'phase': 'basic', 'tier': 'basic'}, 'mlai_user_id': '10',
                           'mlai_company_id': company or self.workspace, 'workspace_id': self.workspace}
                native.require_native_receipt(request.native_security_scope, binding)
                for change in ({'workspace_id': str(uuid4())}, {'mlai_user_id': '11'},
                               {'mlai_company_id': str(uuid4())}, {'purchase': {}},
                               {'purchase': {'phase': 'upgrade', 'tier': 'large'}}):
                    with self.subTest(change=change), self.assertRaises(PermissionDenied):
                        native.require_native_receipt(request.native_security_scope, {**binding, **change})

    def test_delegation_is_available_only_to_explicit_workspace_operations(self):
        for view in (entry.EntryView, entry.AuthorizeView, AuthorizePersonal, views.PreviewView, views.ConfirmView):
            self.assertIs(view.authentication_classes[0], native.NativeSecurityAuthentication)
        for view in (entry.NativeSessionView, views.CaptureView, views.ServiceView):
            self.assertNotIn(native.NativeSecurityAuthentication, view.authentication_classes)
        self.assertIsNone(native.NativeSecurityAuthentication().authenticate(SimpleNamespace(COOKIES={})))

    def test_mint_view_refuses_general_browser_cookie_and_returns_uncacheable_native_token(self):
        from rest_framework.test import APIRequestFactory
        from community_chat.account_cookies import ACCESS_COOKIE
        self.session.user.is_authenticated = True
        self.session.installation_id = uuid4()
        self.session.origin = 'https://chat.mlai.au'
        self.session.platform = 'ios'
        self.session.name = 'Test phone'
        factory = APIRequestFactory()
        path = '/api/v1/my-startup/cybertest/native-session/'
        with (patch('community_chat.authentication.authenticate_access_token', return_value=self.session),
              patch('community_chat.onboarding.require_community_access')):
            request = factory.post(path, {'company_id': self.company}, format='json',
                                   HTTP_AUTHORIZATION=self.mint.headers['Authorization'])
            response = entry.NativeSessionView.as_view()(request)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Cache-Control'], 'private, no-store')
            self.assertEqual(set(response.data), {'expires_in', 'token'})
            request = factory.post(path, {'company_id': self.company}, format='json',
                                   HTTP_ORIGIN=self.session.origin)
            request.COOKIES[ACCESS_COOKIE] = ACCESS_TOKEN_PREFIX + 'synthetic'
            with override_settings(COMMUNITY_CHAT_ALLOWED_ORIGINS=[self.session.origin]):
                response = entry.NativeSessionView.as_view()(request)
            self.assertEqual(response.status_code, 401)

    def test_receipt_read_and_confirmation_require_actual_stored_binding(self):
        from . import cybertest_checkout as checkout
        from .cybertest_policy import token_digest
        _, request = self.issue()
        native.NativeSecurityAuthentication().authenticate(request)
        quote_id, handoff = uuid4(), 'A'*43
        row = SimpleNamespace(handoff_hash=token_digest(handoff), user_id=10,
                              binding={'mlai_user_id': '10', 'workspace_id': str(uuid4()), 'purchase': {}})
        self.session.user.is_active = True
        with patch.object(checkout, '_get', return_value=row) as read, patch.object(checkout, '_current_mode'):
            with self.assertRaises(PermissionDenied):
                checkout.preview(quote_id, handoff, self.session.user, native_scope=request.native_security_scope)
            read.assert_called_once_with(quote_id)
            with self.assertRaises(PermissionDenied):
                # Exercise the transaction body with its locked receipt, without
                # opening a database connection in this isolated contract suite.
                checkout.confirm.__wrapped__(quote_id, handoff, self.session.user,
                                             expected_points=10, native_scope=request.native_security_scope)
            read.assert_called_with(quote_id, lock=True)
