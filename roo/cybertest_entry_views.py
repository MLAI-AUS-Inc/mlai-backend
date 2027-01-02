"""Explicit local, staging and production entry with revalidated company access."""
import hashlib
import re
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from community_chat.account_sessions import _valid_session, _validate_device_owner
from community_chat.authentication import CommunityChatAccountAuthentication
from rest_framework.permissions import IsAuthenticated
from .cybertest_native_session import NativeSecurityAuthentication, issue_native_session, require_native_company
from community_chat.models import CommunityChatAccountSession
from community_chat.my_startup_views import MyStartupAccess
from community_chat.onboarding import require_community_access
from community_chat.roo_avatar.services import saved_portrait
from founder_tools.services import user_may_use_organization
from .cybertest_access import company_access, readable_companies, teammates_may_read
from .cybertest_entry import OWNER, READER, EntryAuthority, EntryError
from .cybertest_models import CybertestCompanyBinding
from .cybertest_paths import base_path
from .cybertest_production_config import production_entry_settings
from .cybertest_views import PrivateView, ServiceView


def local_origin():
    """Validated service origin (legacy name retained for existing callers)."""
    if getattr(settings, 'CYBERTEST_ENTRY_PRODUCTION_ENABLED', False):
        return production_origin()
    value = getattr(settings, 'CYBERTEST_APP_ORIGIN', '').rstrip('/')
    try:
        base_path(getattr(settings, 'CYBERTEST_BASE_PATH', ''))
        parsed = urlsplit(value)
        parsed.port  # Reject malformed authorities before issuing a handoff.
    except ValueError as exc:
        raise EntryError('ENTRY_UNAVAILABLE', 'Cybertest test entry is not configured.', 503) from exc
    if getattr(settings, 'CYBERTEST_ENTRY_STAGING_ENABLED', False):
        backend = settings.CACHES.get('default', {}).get('BACKEND')
        if (settings.DEBUG or getattr(settings, 'CYBERTEST_ENTRY_LOCAL_ENABLED', False)
            or getattr(settings, 'CYBERTEST_BILLING_MODE', 'disabled') not in ('disabled', 'test')
            or not getattr(settings, 'CYBERTEST_PERSISTENT_BINDINGS_ENABLED', False)
            or backend not in ('django.core.cache.backends.redis.RedisCache', 'django_redis.cache.RedisCache')
            or parsed.scheme != 'https' or not parsed.hostname
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
            raise EntryError('ENTRY_UNAVAILABLE', 'Cybertest staging entry is not configured.', 503)
        staging_companies()
        return value
    if (not settings.DEBUG or not getattr(settings, 'CYBERTEST_ENTRY_LOCAL_ENABLED', False)
        or getattr(settings, 'CYBERTEST_BILLING_MODE', 'disabled') == 'live'
        or parsed.scheme != 'http' or parsed.hostname not in ('localhost', '127.0.0.1')
        or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise EntryError('ENTRY_UNAVAILABLE', 'Cybertest local entry is not enabled.', 503)
    return value


def production_companies():
    values = getattr(settings, 'CYBERTEST_PRODUCTION_COMPANY_IDS', [])
    try:
        minimum = 0 if general_access() else 1
        if not isinstance(values, (list, tuple)) or not minimum <= len(values) <= 100:
            raise ValueError()
        return {str(UUID(str(value))) for value in values}
    except (ValueError, TypeError, AttributeError) as exc:
        raise EntryError('ENTRY_UNAVAILABLE', 'Configure the enabled audit companies.', 503) from exc


def general_access():
    """Only explicit production activation enables automatic company enrollment."""
    return (getattr(settings, 'CYBERTEST_ENTRY_PRODUCTION_ENABLED', False) is True
            and getattr(settings, 'CYBERTEST_PRODUCTION_ALL_COMPANIES', False) is True)


def production_origin():
    """Defend the effective runtime settings as well as startup environment."""
    flags = ('CYBERTEST_ENTRY_PRODUCTION_ENABLED', 'CYBERTEST_ENTRY_LOCAL_ENABLED',
             'CYBERTEST_ENTRY_STAGING_ENABLED', 'CYBERTEST_LIVE_BILLING_ENABLED',
             'CYBERTEST_PHASED_SCANS_ENABLED', 'CYBERTEST_PRODUCTION_ALL_COMPANIES', 'DEBUG')
    values = {name: str(getattr(settings, name, False)).lower() for name in flags}
    values.update({name: getattr(settings, name, '') for name in (
        'APP_ENV', 'CYBERTEST_APP_ORIGIN', 'CYBERTEST_BASE_PATH',
        'CYBERTEST_BILLING_MODE', 'CYBERTEST_BILLING_API_KEY')})
    values['CYBERTEST_PRODUCTION_COMPANY_IDS'] = ','.join(sorted(production_companies()))
    try:
        configured = production_entry_settings(values)
        backend = settings.CACHES.get('default', {}).get('BACKEND')
        if (not getattr(settings, 'CYBERTEST_PERSISTENT_BINDINGS_ENABLED', False)
                or backend not in ('django.core.cache.backends.redis.RedisCache', 'django_redis.cache.RedisCache')):
            raise ValueError()
        return configured['CYBERTEST_APP_ORIGIN']
    except ValueError as exc:
        raise EntryError('ENTRY_UNAVAILABLE', 'Cybertest production entry is not configured.', 503) from exc


def staging_companies():
    values = getattr(settings, 'CYBERTEST_STAGING_COMPANY_IDS', [])
    try:
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError()
        return {str(UUID(str(value))) for value in values}
    except (ValueError, TypeError, AttributeError) as exc:
        raise EntryError('ENTRY_UNAVAILABLE', 'Configure the staging test companies.', 503) from exc


def entry_metadata():
    if getattr(settings, 'CYBERTEST_ENTRY_PRODUCTION_ENABLED', False):
        return {'local_test': False, 'entry_mode': 'production'}
    staging = getattr(settings, 'CYBERTEST_ENTRY_STAGING_ENABLED', False)
    return {'local_test': not staging, 'entry_mode': 'staging' if staging else 'local'}


def workspace_for_company(company, *, provision=True):
    if getattr(settings, 'CYBERTEST_PERSISTENT_BINDINGS_ENABLED', False):
        binding = CybertestCompanyBinding.objects.filter(company_id=company.pk).first()
        if binding is None and provision and general_access():
            # Caller has already checked current company ownership. OneToOne
            # makes concurrent first visits converge. Never reactivate an
            # existing pending/revoked row or change its workspace/creator.
            binding, _ = CybertestCompanyBinding.objects.get_or_create(company=company, defaults={
                'workspace_id': uuid4(), 'created_by_id': company.profile.user_id,
                'is_active': True, 'verified_at': timezone.now(),
            })
        if binding is None or not binding.is_active or binding.verified_at is None:
            raise EntryError('COMPANY_UNMAPPED', 'This company has no active audit workspace.', 409)
        return str(binding.workspace_id)
    if not settings.DEBUG or not getattr(settings, 'CYBERTEST_ENTRY_LOCAL_ENABLED', False):
        raise EntryError('ENTRY_UNAVAILABLE', 'Company workspace mapping is not enabled.', 503)
    binding = getattr(settings, 'CYBERTEST_LOCAL_COMPANY_WORKSPACES', {}).get(str(company.pk))
    try:
        return str(UUID(str(binding)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise EntryError('COMPANY_UNMAPPED', 'This local company has no test workspace mapping.', 409) from exc


def _check_company_rollout(company_id):
    """Check entry configuration and rollout without touching a workspace."""
    local_origin()
    if getattr(settings, 'CYBERTEST_ENTRY_PRODUCTION_ENABLED', False) and not general_access() and company_id not in production_companies():
        raise EntryError('COMPANY_UNAVAILABLE', 'This company is not enabled for security scans.', 403)
    if getattr(settings, 'CYBERTEST_ENTRY_STAGING_ENABLED', False) and company_id not in staging_companies():
        raise EntryError('COMPANY_UNAVAILABLE', 'This company is not enabled for the test workspace.', 403)

def dashboard_security_companies(user, companies):
    """Preview allowed entry, without creating bindings or sessions.

    An owner may enter before the first visit. A teammate may enter once there is
    a workspace to read.
    """
    owned = {company.pk for company in companies if company.profile_id and company.profile.user_id == user.pk}
    allowed = owned | readable_companies(user, [company.pk for company in companies if company.pk not in owned])
    eligible = set()
    for company in companies:
        if company.pk not in allowed:
            continue
        try:
            _check_company_rollout(str(company.pk))
            if not getattr(settings, 'CYBERTEST_PERSISTENT_BINDINGS_ENABLED', False):
                workspace_for_company(company, provision=False)
            eligible.add(company.pk)
        except EntryError:
            continue
    if eligible and getattr(settings, 'CYBERTEST_PERSISTENT_BINDINGS_ENABLED', False):
        rows = CybertestCompanyBinding.objects.filter(company_id__in=eligible).values_list(
            'company_id', 'is_active', 'verified_at')
        usable, existing = set(), set()
        for key, active, verified in rows:
            existing.add(key)
            if active and verified is not None:
                usable.add(key)
        return usable | ((eligible & owned) - existing if general_access() else set())
    return eligible


def authorize(session_id, company_id, *, provision=True):
    _check_company_rollout(company_id)
    session = CommunityChatAccountSession.objects.select_related('user').filter(pk=session_id).first()
    if not _valid_session(session, timezone.now()):
        raise EntryError('ACCESS_REVOKED', 'Your MLAI session expired. Sign in again.', 401)
    _validate_device_owner(session)
    return company_identity(session.user, company_id, provision=provision)


def company_identity(user, company_id, *, provision=True):
    """What this person may do in one startup's checks now. The caller knows who they are."""
    require_community_access(user)
    company, role = company_access(user, company_id)
    if not company or (company.organization_id and not user_may_use_organization(user, company.organization)):
        raise EntryError('COMPANY_UNAVAILABLE', 'This company is unavailable.', 403)
    # Only an owner's visit may set up a workspace. A teammate reads what is there.
    provision = provision and role == OWNER
    workspace_id = workspace_for_company(company, provision=provision)
    result = dict(user_id=str(user.pk), company_id=str(company.pk),
                  workspace_id=workspace_id, company_name=company.name)
    if provision and general_access(): result['workspace_provisioning'] = True
    if teammates_may_read(): result['role'] = role
    return result


def authority():
    local_origin()
    return EntryAuthority(cache, authorize)


class EntryErrors:
    def handle_exception(self, exc):
        if isinstance(exc, EntryError):
            return Response({'code': exc.code, 'message': str(exc)}, status=exc.status)
        return super().handle_exception(exc)


class NativeSessionView(EntryErrors, PrivateView):
    """Exchange the installed client's native bearer for a Security-only session."""
    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        return issue_native_session(request)


class EntryView(EntryErrors, MyStartupAccess, PrivateView):
    authentication_classes = (NativeSecurityAuthentication, *MyStartupAccess.authentication_classes)

    def get(self, request):
        origin = local_origin()
        session = request.community_chat_account_session
        require_native_company(request, self.company.pk)
        identity = authorize(str(session.pk), str(self.company.pk))
        return Response({**identity, **entry_metadata(),
                         'start_url': origin + base_path(getattr(settings,'CYBERTEST_BASE_PATH','')) + '/auth/mlai/start?' + urlencode({'company_id': identity['company_id']})})


class AuthorizeView(EntryErrors, MyStartupAccess, PrivateView):
    authentication_classes = (NativeSecurityAuthentication, *MyStartupAccess.authentication_classes)

    def post(self, request):
        origin = local_origin()
        allowed = {'company_id', 'companyId', 'state', 'code_challenge'}
        if not isinstance(request.data, dict) or set(request.data) - allowed:
            raise EntryError('INVALID_ENTRY', 'Unsupported authorization fields.')
        session = request.community_chat_account_session
        require_native_company(request, self.company.pk)
        code = authority().issue(str(session.pk), str(request.user.pk), str(self.company.pk),
                                 request.data.get('state'), request.data.get('code_challenge'))
        callback = origin + base_path(getattr(settings, 'CYBERTEST_BASE_PATH', '')) + '/auth/mlai/callback'
        data = {'callback_url': callback + '?' + urlencode({'code': code, 'state': request.data['state']}),
                **entry_metadata()}
        # The embedded app has no wardrobe access. Keep this optional artwork
        # in the private response, outside the scanner callback and grant.
        if getattr(request, 'native_security_scope', None) is not None:
            try:
                portrait = saved_portrait(request.user)
            except (DatabaseError, KeyError, TypeError, ValueError):
                portrait = None
            if portrait:
                data['roo_portrait_url'] = portrait
        return Response(data)


class ExchangeView(EntryErrors, ServiceView):
    @staticmethod
    def authority_factory():
        return authority()

    def post(self, request):
        if not isinstance(request.data, dict) or set(request.data) != {'code','state','verifier'}:
            raise EntryError('INVALID_ENTRY', 'Invalid exchange.')
        return Response(self.authority_factory().exchange(**request.data))


class EntryInspectServiceThrottle(SimpleRateThrottle):
    """Bound authenticated introspection without consuming checkout capacity."""
    rate = '300/minute'
    scope = 'cybertest_entry_inspect_service'

    def get_cache_key(self, request, view):
        # ServicePermission runs first. There is one configured service identity.
        return self.cache_format % {'scope': self.scope, 'ident': 'service'}


class EntryInspectGrantThrottle(SimpleRateThrottle):
    """Separate sessions fairly; never persist raw grants in throttle keys."""
    # Page assets, two checkout tabs, heartbeats and refreshes share one grant.
    rate = '120/minute'
    scope = 'cybertest_entry_inspect_grant'

    def get_cache_key(self, request, view):
        grant = request.data.get('grant') if isinstance(request.data, dict) else None
        ident = (hashlib.sha256(grant.encode()).hexdigest()
                 if isinstance(grant, str) and re.fullmatch(r'[A-Za-z0-9_-]{43,128}', grant)
                 else 'invalid')
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class InspectView(EntryErrors, ServiceView):
    throttle_classes = [EntryInspectServiceThrottle, EntryInspectGrantThrottle]

    @staticmethod
    def authority_factory():
        return authority()

    def post(self, request):
        if not isinstance(request.data, dict) or set(request.data) != {'grant'}:
            raise EntryError('INVALID_ENTRY', 'Invalid session check.')
        return Response(self.authority_factory().inspect(request.data['grant']))


class GitHubView(EntryErrors, ServiceView):
    """The founder's existing GitHub connection, for the scanner.

    ``{grant}`` returns who the founder is on GitHub and their repositories;
    ``{grant, repository_id, repository}`` returns a read-only token for one.
    """
    throttle_classes = [EntryInspectServiceThrottle, EntryInspectGrantThrottle]

    def post(self, request):
        from . import cybertest_github
        data = request.data if isinstance(request.data, dict) else None
        if data is None or set(data) not in ({'grant'}, {'grant', 'repository_id', 'repository'}):
            raise EntryError('INVALID_ENTRY', 'Invalid GitHub request.')
        import hashlib
        service = authority()
        actor = service.inspect(data["grant"])
        if actor.get('role') == READER:
            raise EntryError('OWNER_REQUIRED', "Only the startup's owner can choose its code.", 403)
        identity = {**actor,
                    "github_selection_key": "cybertest:github:" + hashlib.sha256(data["grant"].encode()).hexdigest()}
        if 'repository_id' in data:
            result = cybertest_github.read_token(identity, data['repository_id'], data['repository'])
        else:
            result = cybertest_github.connection(identity)
        if service.inspect(data["grant"]) != actor:
            raise EntryError("ACCESS_REVOKED", "Sign in again to check GitHub access.", 403)
        return Response(result)
