"""Django-session sign-in handoff for the preregistered Company Context portal.

Tokens are specific to this service, short-lived, and checked against the current
user record. Chat credentials and generic JWTs are never accepted here.
"""
import base64
import hashlib
import re
import secrets
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.http import JsonResponse, HttpResponseRedirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

PREFIX = '/api/v1/auth/company-context/'
ACCESS_SALT = 'company-context.access-token.v1'
CODE_TTL = 60
ACCESS_TTL = 900
PKCE = re.compile(r'^[A-Za-z0-9_-]{43}$')
VERIFIER = re.compile(r'^[A-Za-z0-9._~-]{43,128}$')


def reply(data, status=200):
    response = JsonResponse(data, status=status)
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


def client_config():
    shared = settings.CACHES['default']['BACKEND']
    if not settings.DEBUG and shared not in {
            'django.core.cache.backends.redis.RedisCache', 'django_redis.cache.RedisCache'}:
        raise ValueError('A shared Redis/Valkey cache is required for login')
    client_id = getattr(settings, 'COMPANY_CONTEXT_CLIENT_ID', '')
    redirect = getattr(settings, 'COMPANY_CONTEXT_REDIRECT_URI', '')
    parsed = urlsplit(redirect)
    if (not client_id or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path != '/auth/callback'
            or not (parsed.scheme == 'https' or
                    (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}))):
        raise ValueError('Company Context login is not configured')
    return client_id, redirect


def admin_user(user):
    return bool(user and user.is_authenticated and user.is_active and user.is_superuser)


def current_user(packet):
    user = get_user_model().objects.filter(pk=packet.get('uid')).first()
    if not admin_user(user) or not secrets.compare_digest(
            str(packet.get('session_hash', '')), user.get_session_auth_hash()):
        raise ValueError('Account authority changed')
    return user


def limited(request, action, maximum):
    # Use the direct peer, never an untrusted forwarding header. Ingress should
    # apply its own per-client limit; this shared-cache limit is a backstop.
    key = 'context-auth-rate:' + hashlib.sha256(
        (action + ':' + request.META.get('REMOTE_ADDR', '')).encode()).hexdigest()
    if cache.add(key, 1, timeout=60):
        return False
    try:
        return cache.incr(key) > maximum
    except ValueError:
        return True


@require_GET
def authorize(request):
    try:
        client_id, redirect = client_config()
        query = request.GET
        # Reject repeated security parameters rather than choose one value.
        if any(len(query.getlist(key)) != 1 for key in
               ('client_id', 'redirect_uri', 'response_type', 'state', 'code_challenge', 'code_challenge_method')):
            return reply({'error': 'invalid_request'}, 400)
        state = query.get('state', '')
        if (query.get('client_id') != client_id or query.get('redirect_uri') != redirect
                or query.get('response_type') != 'code' or query.get('code_challenge_method') != 'S256'
                or not PKCE.fullmatch(query.get('code_challenge', ''))
                or not 32 <= len(state) <= 128 or not re.fullmatch(r'[A-Za-z0-9_-]+', state)):
            return reply({'error': 'invalid_request'}, 400)
        if limited(request, 'authorize', 60):
            return reply({'error': 'rate_limited'}, 429)
        if not request.user.is_authenticated:
            # Reuse Django's existing login page and CSRF-protected form.
            response = HttpResponseRedirect('/admin/login/?' + urlencode({'next': request.get_full_path()}))
        elif not admin_user(request.user):
            return reply({'error': 'admin_required'}, 403)
        else:
            packet = {'uid': str(request.user.pk), 'session_hash': request.user.get_session_auth_hash(),
                                  'client_id': client_id, 'redirect_uri': redirect,
                                  'challenge': query['code_challenge']}
            code = secrets.token_urlsafe(32)
            code_key = 'context-auth-code:' + hashlib.sha256(code.encode()).hexdigest()
            if not cache.add(code_key, packet, timeout=CODE_TTL):
                return reply({'error': 'login_unavailable'}, 503)
            response = HttpResponseRedirect(redirect + '?' + urlencode({'code': code, 'state': state}))
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'no-referrer'
        return response
    except ValueError:
        return reply({'error': 'login_unavailable'}, 503)
    except Exception:
        return reply({'error': 'login_unavailable'}, 503)


@csrf_exempt  # No ambient session authority: requires a bound code and PKCE secret.
@require_POST
def token(request):
    try:
        client_id, redirect = client_config()
        data = request.POST
        if limited(request, 'token', 120):
            return reply({'error': 'rate_limited'}, 429)
        if any(len(data.getlist(key)) != 1 for key in
               ('grant_type', 'client_id', 'redirect_uri', 'code', 'code_verifier')):
            return reply({'error': 'invalid_grant'}, 400)
        verifier = data.get('code_verifier', '')
        if (data.get('grant_type') != 'authorization_code' or data.get('client_id') != client_id
                or data.get('redirect_uri') != redirect or not VERIFIER.fullmatch(verifier)
                or not PKCE.fullmatch(data.get('code', ''))):
            return reply({'error': 'invalid_grant'}, 400)
        code_key = 'context-auth-code:' + hashlib.sha256(data['code'].encode()).hexdigest()
        packet = cache.get(code_key)
        if not isinstance(packet, dict):
            return reply({'error': 'invalid_grant'}, 400)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).decode().rstrip('=')
        if (packet.get('client_id') != client_id or packet.get('redirect_uri') != redirect
                or not secrets.compare_digest(packet.get('challenge', ''), challenge)):
            return reply({'error': 'invalid_grant'}, 400)
        user = current_user(packet)
        # Shared cache.add is atomic, so concurrent exchanges have one winner.
        consumed = 'context-auth-consumed:' + hashlib.sha256(data['code'].encode()).hexdigest()
        if not cache.add(consumed, True, timeout=CODE_TTL + 30):
            return reply({'error': 'invalid_grant'}, 400)
        cache.delete(code_key)
        access = signing.dumps({'uid': str(user.pk), 'session_hash': user.get_session_auth_hash(),
                                'aud': 'company-context', 'client_id': client_id,
                                'nonce': secrets.token_urlsafe(32)}, salt=ACCESS_SALT)
        return reply({'access_token': access, 'token_type': 'Bearer', 'expires_in': ACCESS_TTL})
    except (signing.BadSignature, ValueError, TypeError, KeyError):
        return reply({'error': 'invalid_grant'}, 400)
    except Exception:
        return reply({'error': 'login_unavailable'}, 503)


@require_GET
def userinfo(request):
    try:
        client_id, _ = client_config()
        if limited(request, 'userinfo', 600):
            return reply({'error': 'rate_limited'}, 429)
        header = request.headers.get('Authorization', '')
        if not header.startswith('Bearer ') or len(header) > 4096:
            return reply({'error': 'invalid_token'}, 401)
        packet = signing.loads(header[7:], salt=ACCESS_SALT, max_age=ACCESS_TTL)
        if packet.get('aud') != 'company-context' or packet.get('client_id') != client_id:
            return reply({'error': 'invalid_token'}, 401)
        user = current_user(packet)
        return reply({'id': str(user.pk), 'name': user.full_name or user.email, 'is_admin': True})
    except (signing.BadSignature, ValueError, TypeError, KeyError):
        return reply({'error': 'invalid_token'}, 401)
    except Exception:
        return reply({'error': 'login_unavailable'}, 503)
