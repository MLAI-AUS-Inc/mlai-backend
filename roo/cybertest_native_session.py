"""Delegated account authentication for an installed client's Basic review only."""
import hashlib
import re
import secrets
from uuid import UUID

from django.core.cache import cache
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.response import Response

from community_chat.account_sessions import (
    ACCESS_TOKEN_PREFIX, InvalidAccountSession, _valid_session,
    _validate_device_owner, validate_browser_account_binding,
)
from community_chat.models import CommunityChatAccountSession
from .cybertest_entry import EntryError
from .cybertest_personal_scope import workspace_id


COOKIE = 'mlai_security_access'
ORIGIN = 'https://chat.mlai.au'
TTL_SECONDS = 15 * 60
_NATIVE_CLIENTS = {'mlai-chat-desktop', 'mlai-chat-ios', 'mlai-chat-android'}


def _cache_key(token):
    return 'cybertest:native-basic:' + hashlib.sha256(token.encode('ascii')).hexdigest()


def _identity(session, company_id, *, provision):
    # Reuse the same account, company, membership and active workspace checks
    # as web sign-in and the existing service grant introspector.
    if company_id is None:
        from .cybertest_personal import personal_identity
        return personal_identity(str(session.pk), workspace_id(session.user.community_chat_profile_id))
    from .cybertest_entry_views import authorize
    return authorize(str(session.pk), company_id, provision=provision)


def _invalid():
    return AuthenticationFailed('Reopen Security from your signed-in app.')


class NativeSecurityAuthentication(BaseAuthentication):
    """Installed only on Security entry, authorization and checkout consent."""

    def authenticate_header(self, request):
        return 'Bearer'

    def authenticate(self, request):
        if COOKIE not in request.COOKIES:
            return None
        token = request.COOKIES[COOKIE]
        if (not isinstance(token, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{43}', token)
                or request.headers.get('Origin') != ORIGIN or request.headers.get('Authorization')):
            raise _invalid()
        scope = cache.get(_cache_key(token))
        if not scope:
            raise _invalid()
        session = CommunityChatAccountSession.objects.select_related('user').filter(
            pk=scope['session_id'], user_id=scope['user_id'], public_key=scope['public_key'],
            access_token_hash=scope['access_hash'], client_id__in=_NATIVE_CLIENTS,
        ).first()
        now = timezone.now()
        if not _valid_session(session, now) or session.access_expires_at <= now:
            raise _invalid()
        try:
            validate_browser_account_binding(session, request.headers.get('X-MLAI-Public-Key', ''))
            _validate_device_owner(session)
            identity = _identity(session, scope['company_id'], provision=False)
        except InvalidAccountSession as exc:
            raise _invalid() from exc
        except EntryError as exc:
            if exc.status == 401:
                raise _invalid() from exc
            raise PermissionDenied('This review workspace is unavailable.') from exc
        if identity['workspace_id'] != scope['workspace_id'] or identity['user_id'] != scope['user_id']:
            raise PermissionDenied('This review workspace changed. Reopen Security.')
        request.native_security_scope = scope
        request.community_chat_account_session = session
        request.community_chat_public_key = session.public_key
        return session.user, session


def require_native_company(request, company_id):
    """Keep personal and selected-company entry paths mutually exclusive."""
    scope = getattr(request, 'native_security_scope', None)
    if scope is not None and scope['company_id'] != (str(company_id) if company_id is not None else None):
        raise PermissionDenied('Open Security for this workspace first.')


def require_native_receipt(scope, binding):
    """Compare the captured receipt's immutable purchase and payer with the delegate."""
    if scope is None:
        return
    purchase = binding.get('purchase') or {}
    if (purchase.get('phase') != 'basic' or purchase.get('tier') != 'basic'
            or binding.get('mlai_user_id') != scope['user_id']
            or binding.get('mlai_company_id') != (scope['company_id'] or scope['workspace_id'])
            or binding.get('workspace_id') != scope['workspace_id']):
        raise PermissionDenied('This Basic checkout is outside the selected review workspace.')


def issue_native_session(request):
    """Mint a short-lived opaque token after checking the native bearer and selected workspace."""
    session = request.community_chat_account_session
    if (not request.headers.get('Authorization', '').startswith('Bearer ' + ACCESS_TOKEN_PREFIX)
            or session.client_id not in _NATIVE_CLIENTS):
        raise _invalid()
    if not isinstance(request.data, dict) or set(request.data) != {'company_id'}:
        raise ValidationError('Select a company or explicitly choose personal Security.')
    company_id = request.data['company_id']
    if company_id is not None:
        try:
            company_id = str(UUID(company_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValidationError('Choose a valid startup.') from exc
    try:
        validate_browser_account_binding(session, request.headers.get('X-MLAI-Public-Key'))
        identity = _identity(session, company_id, provision=True)
    except InvalidAccountSession as exc:
        raise _invalid() from exc
    now = timezone.now()
    ttl = min(TTL_SECONDS, int((min(session.access_expires_at, session.expires_at) - now).total_seconds()))
    if ttl < 1:
        raise _invalid()
    token = secrets.token_urlsafe(32)
    cache.set(_cache_key(token), {
        'session_id': str(session.pk), 'public_key': session.public_key,
        'access_hash': session.access_token_hash, 'user_id': str(session.user_id),
        'company_id': company_id, 'workspace_id': identity['workspace_id'],
    }, timeout=ttl)
    return Response({'token': token, 'expires_in': ttl})
