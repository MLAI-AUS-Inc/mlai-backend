"""Row-locked startup membership without creating owner-level company rows."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import timedelta
import hashlib
import importlib
import logging
import secrets
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from core.models import User
from content_factory.models import OrganizationContentConfig
from content_factory.saved_values import mapping, stamp
from organizations.models import Organization
from . import membership
from .models import StartupMembership, VibeRaisingCompany

logger = logging.getLogger(__name__)
KEY = 'startup_team'
NEEDS = ('read', 'write_articles', 'publish', 'spend_startup_points')
_member_context = ContextVar('startup_team_member_context', default=None)
ARTICLE_WORKFLOWS = frozenset({'article_generation', 'direct_generate', 'confirmed_topic'})


class TeamError(ValueError):
    """A closed requester-safe error that exposes no tenant or person identity."""
    def __init__(self, reason, detail, status=403, *, retry_at=None):
        self.reason, self.detail, self.status = reason, detail, status
        self.retry_at = retry_at
        super().__init__(detail)


def enabled():
    """The membership rollout is independent of domain auto-join."""
    return bool(getattr(settings, 'MY_STARTUP_TEAM_ENABLED', False))


def _valid_user(user):
    return bool(getattr(user, 'is_authenticated', False) and getattr(user, 'is_active', False))


def _verified(user):
    return _valid_user(user) and bool(user.email_verified_at and user.email and user.email.count('@') == 1)


def _config(organization):
    return OrganizationContentConfig.objects.filter(organization=organization).first()


def _roster(config):
    value = mapping(getattr(config, 'pillar_strategy', {})).get(KEY)
    return deepcopy(value) if isinstance(value, dict) and type(value.get('version')) is int and value['version'] == 1 else None


def pinned_owner(organization):
    """Return (roster_exists, owner_id); a departed owner never falls through."""
    if organization is None or not getattr(organization, 'pk', None) or getattr(getattr(organization, '_state', None), 'adding', True):
        return False, None
    config = _config(organization)
    strategy = mapping(getattr(config, 'pillar_strategy', {}))
    if KEY not in strategy:
        return False, None
    roster = _roster(config)
    owner = roster.get('owner_user_id') if roster else None
    if type(owner) is not int or not VibeRaisingCompany.objects.filter(organization=organization, profile__user_id=owner, profile__user__is_active=True).exists():
        return True, None
    return True, owner


def _owner(organization):
    from .services import organization_owner_user_id
    return organization_owner_user_id(organization)


def _member(roster, user):
    return next((row for row in (roster or {}).get('members', []) if isinstance(row, dict)
                 and row.get('user_id') == user.pk and row.get('state') in {'active', 'unconfirmed'}), None)


@contextmanager
def _locked(organization, *, create=False):
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=organization.pk)
        config = OrganizationContentConfig.objects.select_for_update().filter(organization=organization).first()
        if config is None and create:
            config = OrganizationContentConfig.objects.create(organization=organization)
        roster = _roster(config)
        if roster is None and create:
            if KEY in mapping(getattr(config, 'pillar_strategy', {})):
                raise TeamError('not_available', 'The team needs an ownership review.', 409)
            owner = _owner(organization)
            if owner is None:
                raise TeamError('not_available', 'The team needs an ownership review.', 409)
            roster = {'version': 1, 'owner_user_id': owner, 'frozen': False, 'members': [],
                      'requests': [], 'invite': None, 'history': []}
            company = VibeRaisingCompany.objects.filter(organization=organization, profile__user_id=owner).order_by('created_at', 'pk').first()
            if company:
                roster['company'] = {'id': str(company.pk), 'name': company.name, 'domain': company.domain}
        yield config, roster


@contextmanager
def _seen(organization):
    """What ``_locked`` yields, for a page that only shows. Nothing is held, so nothing may be saved."""
    with transaction.atomic():
        config = _config(organization)
        yield config, _roster(config)


def _save(config, roster):
    OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy={**mapping(config.pillar_strategy), KEY: roster})


def _history(roster, event, actor, subject, now):
    roster['history'] = (list(roster.get('history') or []) + [{'at': now.isoformat(), 'event': event,
        'actor_user_id': getattr(actor, 'pk', actor), 'subject_user_id': getattr(subject, 'pk', subject)}])[-50:]


def _manage(user, organization, roster):
    workspace = membership.shared_workspace(organization)
    if workspace:
        if not membership.has_membership(user, workspace):
            raise TeamError('not_found', 'Startup not found.', 404)
        return
    if not _valid_user(user) or not roster or roster.get('frozen') or _owner(organization) != user.pk:
        raise TeamError('owner_only', 'Only the startup owner can do this.')


def _rights(user, organization, roster):
    member = _member(roster, user)
    if not _valid_user(user) or member is None:
        return frozenset()
    if roster.get('frozen') or _owner(organization) is None:
        return frozenset({'read'})
    rights = {'read', 'write_articles'}
    if member['state'] == 'active':
        if mapping(member.get('rights')).get('publish') is True:
            rights.add('publish')
        if mapping(member.get('rights')).get('billing') is True:
            rights.add('spend_startup_points')
    return frozenset(rights)


def viewer_role(user, organization):
    """Re-resolve current ownership or membership, without a permission cache."""
    if not _valid_user(user) or organization is None:
        return None
    workspace = membership.shared_workspace(organization)
    if workspace:
        return 'owner' if membership.has_membership(user, workspace) else None
    with _locked(organization) as (_, roster):
        if _owner(organization) == user.pk:
            return 'owner'
        return 'member' if enabled() and _member(roster, user) else None


def only_invited(user, organization, config=None):
    """Whether this person was invited to a startup of the older kind. In a shared one nobody is only invited.

    For what a page shows, so nothing is locked. Who acts is asked again with the lock.
    """
    if not enabled() or not _valid_user(user) or _member(_roster(config or _config(organization)), user) is None:
        return False
    return membership.shared_workspace(organization) is None and _owner(organization) != user.pk


def member_may_publish(user, organization):
    """Owners publish; only currently active members with explicit rights may."""
    if not _valid_user(user):
        return False
    workspace = membership.shared_workspace(organization)
    if workspace:
        return membership.has_membership(user, workspace)
    with _locked(organization) as (_, roster):
        if _owner(organization) == user.pk:
            return not roster or not roster.get('frozen')
        return enabled() and 'publish' in _rights(user, organization, roster)


def member_may_spend(user, organization):
    """A member uses startup billing only with a current explicit billing grant."""
    workspace = membership.shared_workspace(organization)
    if workspace:
        return membership.has_membership(user, workspace)
    if not enabled() or not _valid_user(user):
        return False
    with _locked(organization) as (_, roster):
        return 'spend_startup_points' in _rights(user, organization, roster)


def member_may_use_run(user, run):
    """Allow member article access only within the run's actual saved tenant."""
    if not getattr(run, 'organization_id', None):
        return False
    role = viewer_role(user, run.organization)
    return role == 'owner' or (role == 'member' and run.workflow in ARTICLE_WORKFLOWS)


def member_context(user, company_id, *, need, passive=False):
    """Build an explicit member context, never a founder company ownership row."""
    from .services import get_or_create_founder_profile, read_founder_profile
    profile_for = read_founder_profile if passive else get_or_create_founder_profile
    if not enabled() or need not in NEEDS or not _valid_user(user):
        return None
    company = VibeRaisingCompany.objects.select_related('organization', 'profile').filter(pk=company_id).first()
    if company is None:
        config = OrganizationContentConfig.objects.select_related('organization').filter(
            pillar_strategy__startup_team__company__id=str(company_id)).first()
        if config is None:
            return None
        # A departed owner's deleted company has only a read-only descriptor.
        # This unsaved instance never grants ownership or creates a company row.
        saved = mapping(mapping(config.pillar_strategy).get(KEY)).get('company')
        company = VibeRaisingCompany(pk=company_id, name=saved.get('name', ''), domain=saved.get('domain', ''),
            organization=config.organization, profile=profile_for(user))
    if company.organization_id is None:
        return None
    if membership.shared_workspace(company.organization):
        return None
    with _locked(company.organization) as (_, roster):
        rights = _rights(user, company.organization, roster)
        if need not in rights:
            return None
        from .services import FounderCompanyContext
        return FounderCompanyContext(profile=profile_for(user), company=company,
            organization=company.organization, role='member', rights=rights)


def member_context_for_domain(user, domain, *, need):
    """The same context, for a caller that knows the startup by its website only."""
    organization = Organization.objects.filter(domain__iexact=domain).first()
    company = organization and VibeRaisingCompany.objects.filter(
        organization=organization, profile__user_id=_owner(organization)).order_by('created_at', 'pk').first()
    return member_context(user, company.pk, need=need) if company else None


def bind_member_context(context, *, need='read'):
    """Bind only a context already authorized by the exact route allowlist."""
    return _member_context.set((context, need))


def reset_member_context(token):
    """Reset in the request dispatch finally, including raised exceptions."""
    _member_context.reset(token)


def bound_member_context(user, company_id):
    """Return the request-local context only for the exact user/company pair."""
    binding = _member_context.get()
    if binding is None:
        return None
    context, need = binding
    if context.profile.user_id != user.pk or str(context.company.pk) != str(company_id):
        return None
    return member_context(user, company_id, need=need)


def notification_recipients(organization, *, item, ask=None):
    """Resolve one-recipient candidates; owner-only asks never reach members."""
    workspace = membership.shared_workspace(organization)
    if workspace:
        return User.objects.filter(pk__in=membership.active_memberships(workspace).values('user_id')).order_by('pk')
    owner = _owner(organization)
    ids = {owner} if owner else set()
    if enabled() and isinstance(item, str) and item.startswith('article') and ask not in {
            'authorize_github', 'approve_join_request', 'agree_terms', 'describe_customer'}:
        with _locked(organization) as (_, roster):
            ids.update(row.get('user_id') for row in (roster or {}).get('members', []) if row.get('state') in {'active', 'unconfirmed'})
    return list(User.objects.filter(pk__in=ids, is_active=True).order_by('pk'))


def pending_request_count(organization):
    """Count only current pending requests for the owner's journey."""
    return len(pending_request_ids(organization))


def pending_request_ids(organization):
    """Read opaque pending IDs for individually deduplicated owner notices."""
    if not (enabled() or membership.shared_workspace(organization)):
        return []
    now = timezone.now()
    with _locked(organization) as (_, roster):
        return [row['request_id'] for row in (roster or {}).get('requests', [])
                if row.get('state') == 'pending' and (stamp(row.get('expires_at')) or now) > now]


def _join_target(organization, config, roster):
    """The one open workspace this reference could name. No permissive fallback."""
    if ((roster or {}).get("frozen")
            or roster is None and KEY in mapping(getattr(config, "pillar_strategy", None))
            or mapping(mapping(getattr(config, "pillar_strategy", None)).get("startup_profile_details")).get("researchDraft")):
        return None
    companies = list(VibeRaisingCompany.objects.filter(organization=organization)[:2])
    if (len(companies) != 1 or companies[0].closed_at or companies[0].email_invites_enabled
            or not enabled() and companies[0].membership_policy != VibeRaisingCompany.SHARED_ACCESS):
        return None
    owner = _owner(organization)
    if owner is None or not User.objects.filter(pk=owner, is_active=True).exists():
        return None
    return {"company_id": str(companies[0].pk), "owner_id": owner, "domain": organization.domain}


def claim_join_reference(*, user, organization):
    """Do not suggest requesting access to a closed, frozen or invitation-only team."""
    if not _verified(user) or organization is None:
        return None
    from .profile_fields import visible_companies

    if not visible_companies(VibeRaisingCompany.objects.filter(organization=organization, closed_at=None)).exists():
        return None
    config = _config(organization)
    roster = _roster(config)
    if roster is None and KEY in mapping(getattr(config, 'pillar_strategy', {})):
        return None
    try:
        _existing_join_result(user, organization, membership.shared_workspace(organization), roster or {}, timezone.now())
    except TeamError:
        return None
    return issue_join_reference(user=user, organization=organization)


def issue_join_reference(*, user, organization):
    """Issue a user-bound opaque reference only for a currently requestable team."""
    if not _verified(user) or organization is None:
        return None
    config = _config(organization)
    target = _join_target(organization, config, _roster(config))
    if not target or target["owner_id"] == user.pk:
        return None
    nonce = secrets.token_urlsafe(16)
    try:
        cache.set("startup_team:join-ref:" + hashlib.sha256(nonce.encode()).hexdigest(),
                  {"user_id": user.pk, "organization_id": organization.pk, "target": target}, timeout=7 * 86400)
    except Exception:
        logger.warning("startup_team_reference_unavailable")
        return None
    return nonce


def _my_rosters(user, *, requests=False):
    """Narrow a PostgreSQL read to this user, never lock unrelated organisations."""
    rows = OrganizationContentConfig.objects.filter(pillar_strategy__has_key=KEY)
    if connection.features.supports_json_field_contains:
        key = "requests" if requests else "members"
        rows = rows.filter(pillar_strategy__contains={KEY: {key: [{"user_id": user.pk}]}})
    return rows


def requested_teams(user, *, now=None):
    """Show the requester's own latest status per team without owner or team identity."""
    if not _verified(user):
        return []
    now = now or timezone.now()
    allowed = set(str(pk) for pk in membership.companies_for_user(user).values_list("pk", flat=True))
    allowed.update(str(pk) for pk in member_company_ids(user))
    results = []
    rosters = _my_rosters(user, requests=True).values_list("organization_id", f"pillar_strategy__{KEY}")
    shared = set()
    if not enabled():
        shared = set(VibeRaisingCompany.objects.filter(
            organization_id__in=rosters.values("organization_id"), closed_at=None,
            membership_policy=VibeRaisingCompany.SHARED_ACCESS).values_list("organization_id", flat=True))
    for org_id, saved in rosters:
        roster = mapping(saved)
        row = next((item for item in reversed(roster.get("requests") or [])
                    if mapping(item).get("user_id") == user.pk and item.get("request_id")), None)
        if not row:
            continue
        company_id = mapping(roster.get("company")).get("id")
        result = {"requestId": row["request_id"]}
        if company_id and company_id in allowed:
            result.update(status="joined", companyId=company_id)
        elif row.get("state") == "declined":
            result["status"] = "declined"
        elif (row.get("state") == "pending" and (enabled() or org_id in shared) and not roster.get("frozen")
              and (stamp(row.get("expires_at")) or now) > now):
            result["status"] = "requested"
        else:
            result["status"] = "expired"
        results.append((row.get("created_at") or "", result))
    return [result for _, result in sorted(results, key=lambda pair: pair[0], reverse=True)]


def _rate(user, organization, *, invite=False, now):
    week = now.isocalendar()
    rules = [(f'user:{user.pk}:day:{now.date()}', 3, 2 * 86400),
             (f'user:{user.pk}:week:{week.year}-{week.week}', 10, 8 * 86400)] if not invite else [
             (f'org:{organization.pk}:invite-day:{now.date()}', 10, 2 * 86400)]
    for suffix, limit, timeout in rules:
        key = 'startup_team:rate:' + suffix
        cache.add(key, 0, timeout=timeout)
        try:
            count = cache.incr(key)
        except ValueError:
            raise TeamError('not_available', 'Please try again shortly.', 503) from None
        if count > limit:
            days = 7 - now.weekday() if ":week:" in suffix else 1
            retry = (now + timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
            raise TeamError('rate_limited', 'Please try again later.', 429, retry_at=retry)


def _notify(name, organization, user):
    def notify():
        try:
            callback = getattr(importlib.import_module('content_factory.founder_transitions'), name, None)
            if callback:
                callback(organization, member_user=user)
        except Exception:
            logger.warning('startup_team_notice_pending event=%s user_id=%s', name, user.pk)
    transaction.on_commit(notify)


def _join(roster, user, *, state, via, actor, now):
    member = _member(roster, user)
    if member is not None:
        if member['state'] == 'unconfirmed' and via == 'owner_approval' and actor:
            member.update(state='active', approved_by_user_id=actor.pk, via='owner_approval')
        return member, False
    if user.pk == roster['owner_user_id']:
        return None, False
    if len(roster['members']) >= 100:
        raise TeamError('team_full', 'The team needs an ownership review.', 409)
    member = {'memberId': str(uuid4()), 'user_id': user.pk, 'role': 'member', 'state': state,
        'rights': {'publish': False, 'billing': False}, 'joined_at': now.isoformat(),
        'approved_by_user_id': actor.pk if actor else None, 'via': via}
    roster['members'].append(member)
    _history(roster, 'joined', actor, user, now)
    return member, True


def _auto_join(user, organization):
    if not getattr(settings, 'MY_STARTUP_TEAM_DOMAIN_AUTO_JOIN_ENABLED', False):
        return False
    from content_factory.website_models import WebsiteConnection
    from content_factory.models import WrittenArticle
    if (organization.billing_user_id or WebsiteConnection.objects.filter(organization=organization).exists()
            or WrittenArticle.objects.filter(organization=organization).filter(Q(published_at__isnull=False)
                | Q(publish_status__in=['merged', 'live'])).exists()
            or VibeRaisingCompany.objects.filter(organization=organization).count() != 1):
        return False
    from .startup_team_domains import canonical_host, registrable_domain, denied_domain
    host = canonical_host(organization.domain)
    email_host = canonical_host(user.email.rsplit('@', 1)[-1])
    if not host or host != registrable_domain(host) or denied_domain(host) or denied_domain(email_host):
        return False
    if registrable_domain(email_host) != host:
        return False
    # A typed company domain proves nothing. Require the current owner's
    # consumed email-code proof on the same verified apex, using existing rules.
    from .mailbox_proof import code_received_at, mailbox_proven
    owner = User.objects.filter(pk=_owner(organization), is_active=True).first()
    return bool(owner and code_received_at(user, user.email) and mailbox_proven(owner, organization, host))


def _referenced_organization(user, join_reference):
    """Return the bound workspace and original target for the final locked check."""
    if not isinstance(join_reference, str) or not 16 <= len(join_reference) <= 128:
        return None, None
    try:
        reference = cache.get('startup_team:join-ref:' + hashlib.sha256(join_reference.encode()).hexdigest())
    except Exception:
        raise TeamError('not_available', 'Please try again shortly.', 503) from None
    if not isinstance(reference, dict) or reference.get('user_id') != user.pk:
        return None, None
    return Organization.objects.filter(pk=reference.get('organization_id')).first(), reference


def _existing_join_result(user, organization, workspace, roster, now):
    """Check live team policy and the caller's own membership or open request."""
    if VibeRaisingCompany.objects.filter(organization=organization, email_invites_enabled=True).exists():
        raise TeamError('invite_closed', 'Use an email invitation to join.', 409)
    if not (workspace or enabled()):
        raise TeamError('not_found', 'Not found.', 404)
    owner = _owner(organization)
    if roster.get('frozen') or owner is None:
        raise TeamError('not_available', 'The team needs an ownership review.', 409)
    if workspace:
        if membership.has_membership(user, workspace):
            return {'status': 'joined', 'companyId': str(workspace.pk)}
    elif _member(roster, user) or owner == user.pk:
        return {'status': 'joined'}
    if any(row.get('user_id') == user.pk and row.get('state') == 'pending'
           and (stamp(row.get('expires_at')) or now) > now for row in roster.get('requests', [])):
        return {'status': 'already_requested'}
    return None


def _has_domain_history(user, domain):
    # The response carries a query count in Server-Timing. Run the same check
    # for unknown and unrelated domains before inspecting any team policy.
    if membership.companies_for_user(user).filter(organization__domain=domain).exists():
        return True
    fields = OrganizationContentConfig.objects.filter(organization__domain=domain).values_list(
        'pillar_strategy__startup_team__requests', 'pillar_strategy__startup_team__members',
    ).first()
    return bool(fields and any(
        isinstance(row, dict) and row.get('user_id') == user.pk
        for rows in fields if isinstance(rows, list) for row in rows
    ))


def join_request_status(*, user, domain=None, join_reference=None, now=None):
    """Read one request without creating a startup, a roster or a team request.

    Only a verified work domain or a previously issued reference can open a
    fresh request. Returning applicants may still see their own live result
    after losing the reference, including when using a personal email.
    """
    from .profile_fields import visible_companies
    from .services import claimed_organization, normalize_company_domain
    from .startup_team_domains import canonical_host, denied_domain, registrable_domain

    if not _verified(user):
        raise TeamError('email_unverified', 'Verify your email before joining the team.')
    closed = {'status': 'closed'}
    if domain is not None:
        host = canonical_host(domain)
        if join_reference is not None or not host:
            raise TeamError('invalid_domain', 'Enter a single website domain.', 400)
        normalized = normalize_company_domain(host)
        email_host = canonical_host(user.email.rsplit('@', 1)[-1])
        matching_domain = (not denied_domain(host) and not denied_domain(email_host)
                           and normalized == registrable_domain(email_host))
        if not matching_domain and not _has_domain_history(user, normalized):
            return closed
        organization = claimed_organization(host)
    else:
        organization, reference = _referenced_organization(user, join_reference)
        matching_domain = False
    if organization is None:
        return closed
    if not visible_companies(VibeRaisingCompany.objects.filter(organization=organization, closed_at=None)).exists():
        return closed
    config = _config(organization)
    roster = _roster(config)
    if roster is None and KEY in mapping(getattr(config, 'pillar_strategy', {})):
        return closed
    if domain is None and (_join_target(organization, config, roster) or {}) != reference.get('target'):
        return closed
    roster = roster or {}
    try:
        result = _existing_join_result(
            user, organization, membership.shared_workspace(organization), roster, now or timezone.now(),
        )
    except TeamError:
        return closed
    if result:
        return result
    if any(row.get('user_id') == user.pk for row in roster.get('requests', [])):
        # A declined or expired request must never look like a fresh offer.
        return closed
    if matching_domain:
        join_reference = issue_join_reference(user=user, organization=organization)
    return {'status': 'available', 'joinReference': join_reference} if join_reference else closed


def request_join(*, user, join_reference, now=None):
    """Request membership without revealing the tenant or the owner to a caller."""
    if not _verified(user):
        raise TeamError('email_unverified', 'Verify your email before joining the team.')
    organization, reference = _referenced_organization(user, join_reference)
    if organization is None:
        raise TeamError('not_allowed', 'This request is not available.')
    now = now or timezone.now()
    with _locked(organization, create=True) as (config, roster):
        workspace = membership.shared_workspace(organization)
        organization.refresh_from_db()
        result = _existing_join_result(user, organization, workspace, roster, now)
        target = _join_target(organization, config, roster)
        if target is None or target != reference.get("target"):
            raise TeamError('not_available', 'Ask a teammate to send you an invitation.', 409)
        if result:
            return result
        _rate(user, organization, now=now)
        deadlines = [stamp(row.get('expires_at')) for row in roster['requests']
                     if row.get('state') == 'pending' and (stamp(row.get('expires_at')) or now) > now]
        if len(deadlines) >= 10:
            raise TeamError('rate_limited', 'Please try again later.', 429, retry_at=min(deadlines))
        if not workspace and _auto_join(user, organization):
            _join(roster, user, state='unconfirmed', via='domain', actor=None, now=now)
            roster['requests'].append({'request_id': str(uuid4()), 'user_id': user.pk, 'state': 'pending',
                'created_at': now.isoformat(), 'expires_at': (now + timedelta(days=7)).isoformat(),
                'decided_at': None, 'decided_by_user_id': None})
            _save(config, roster)
            _notify('notify_member_joined', organization, user)
            return {'status': 'joined'}
        roster['requests'] = [row for row in roster['requests'] if row.get('state') == 'pending' or
                              (stamp(row.get('created_at')) or now) > now - timedelta(days=30)][-100:]
        roster['requests'].append({'request_id': str(uuid4()), 'user_id': user.pk, 'state': 'pending',
            'created_at': now.isoformat(), 'expires_at': (now + timedelta(days=7)).isoformat(),
            'decided_at': None, 'decided_by_user_id': None})
        _history(roster, 'requested', user, user, now)
        _save(config, roster)
    return {'status': 'requested'}


def decide_request(*, organization, user, request_id, decision, now=None):
    """Let the pinned owner decide a currently pending unexpired request once."""
    if decision not in {'approve', 'decline'}:
        raise TeamError('invalid_decision', 'Choose approve or decline.', 400)
    now = now or timezone.now()
    with _locked(organization, create=True) as (config, roster):
        _manage(user, organization, roster)
        row = next((row for row in roster['requests'] if row.get('request_id') == str(request_id)), None)
        workspace = membership.shared_workspace(organization)
        if workspace and row and row.get('state') == ('approved' if decision == 'approve' else 'declined'):
            return {'status': row['state']}
        if row is None or row.get('state') != 'pending' or (stamp(row.get('expires_at')) or now) <= now:
            raise TeamError('request_closed', 'This request has already closed.', 409)
        member_user = User.objects.filter(pk=row['user_id'], is_active=True, email_verified_at__isnull=False).first()
        if decision == 'approve' and member_user is None:
            raise TeamError('email_unverified', 'The requester must verify their email.', 409)
        row.update(state='approved' if decision == 'approve' else 'declined', decided_at=now.isoformat(), decided_by_user_id=user.pk)
        if decision == 'approve':
            if workspace:
                _admit_shared(workspace, member_user, source='request', actor=user, now=now)
            else:
                _join(roster, member_user, state='active', via='owner_approval', actor=user, now=now)
            _notify('notify_join_approved', organization, member_user)
        else:
            unconfirmed = next((member for member in roster['members'] if member.get('user_id') == row['user_id']
                                and member.get('state') == 'unconfirmed'), None)
            if unconfirmed:
                roster['members'].remove(unconfirmed)
                from content_factory.founder_journey_alerts import queue_founder_journey_alert
                transaction.on_commit(lambda: queue_founder_journey_alert(organization=organization,
                    alert_reason='domain_claim_disputed', details={'claimant_user_id': row['user_id']}))
        _history(roster, 'approved' if decision == 'approve' else 'declined', user, row['user_id'], now)
        _save(config, roster)
    return {'status': row['state']}


def update_member(*, organization, user, member_id, rights=None, remove=False, now=None):
    """Recheck management or self-leave inside the same membership row lock."""
    now = now or timezone.now()
    with _locked(organization, create=True) as (config, roster):
        workspace = membership.shared_workspace(organization)
        if workspace:
            _manage(user, organization, roster)
            if not remove:
                raise TeamError('equal_access', 'Everyone on this team has full startup access.', 409)
            members = membership.active_memberships(workspace)
            target = members.filter(pk=member_id).select_related('user').first()
            if target is None:
                raise TeamError('not_found', 'Not found.', 404)
            if not members.exclude(pk=target.pk).exists():
                raise TeamError('last_member', 'Invite someone else or close the startup for everyone.', 409)
            membership.remove(workspace, target, actor=user, now=now)
            if mapping(roster.get('invite')).get('created_by_user_id') == target.user_id:
                roster['invite'] = None
            for pending in roster['requests']:
                if pending.get('user_id') == target.user_id and pending.get('state') == 'pending':
                    pending.update(state='withdrawn', decided_at=now.isoformat(), decided_by_user_id=user.pk)
            _save(config, roster)
            return {'status': 'removed'}
        row = next((row for row in roster['members'] if row.get('memberId') == str(member_id)), None)
        if row is None:
            raise TeamError('not_found', 'Not found.', 404)
        if not (remove and row['user_id'] == user.pk):
            _manage(user, organization, roster)
        if remove:
            roster['members'].remove(row)
            from .startup_email_invitations import revoke_open
            removed_user = User.objects.filter(pk=row['user_id']).first()
            if removed_user:
                revoke_open(organization, now, person=removed_user)
            _history(roster, 'removed', user, row['user_id'], now)
            if row['state'] == 'unconfirmed':
                from content_factory.founder_journey_alerts import queue_founder_journey_alert
                transaction.on_commit(lambda: queue_founder_journey_alert(organization=organization,
                    alert_reason='domain_claim_disputed', details={'claimant_user_id': row['user_id']}))
        else:
            if not isinstance(rights, dict) or set(rights) - {'publish', 'billing'} or any(type(v) is not bool for v in rights.values()):
                raise TeamError('invalid_rights', 'Choose valid team permissions.', 400)
            if row['state'] != 'active' and any(rights.values()):
                raise TeamError('not_allowed', 'Confirm this member before granting permissions.')
            row['rights'] = {**mapping(row.get('rights')), **rights}
            _history(roster, 'rights_changed', user, row['user_id'], now)
        _save(config, roster)
    return {'status': 'removed' if remove else 'updated'}


def invite_link(*, organization, user, action, now=None):
    """Return a fresh fragment token once; store only its SHA-256 and limits."""
    if action not in {'create', 'revoke'}:
        raise TeamError('invalid_action', 'Choose create or revoke.', 400)
    now = now or timezone.now()
    with _locked(organization, create=True) as (config, roster):
        _manage(user, organization, roster)
        if VibeRaisingCompany.objects.filter(organization=organization, email_invites_enabled=True).exists():
            raise TeamError('invite_closed', 'Use an email invitation to join.', 409)
        token = secrets.token_urlsafe(32) if action == 'create' else None
        roster['invite'] = {'token_sha256': hashlib.sha256(token.encode()).hexdigest(), 'created_at': now.isoformat(),
            'created_by_user_id': user.pk, 'expires_at': (now + timedelta(days=7)).isoformat(), 'uses': 0, 'max_uses': 5} if token else None
        _save(config, roster)
    if token:
        frontend = str(getattr(settings, 'COMMUNITY_CHAT_FRONTEND_URL', '') or '').rstrip('/')
        return {'url': f'{frontend}/my-startup/join#{token}', 'expiresAt': roster['invite']['expires_at']}
    return {'status': 'revoked'}


def _admit_shared(workspace, user, *, source, actor, now):
    if (membership.active_memberships(workspace).count() >= 100
            and not membership.has_membership(user, workspace)):
        raise TeamError('team_full', 'This team has reached its member limit.', 409)
    return membership.admit(workspace, user, source=source, actor=actor, now=now)


def join_invite(*, user, token, now=None):
    """Consume one verified invite use under the organization lock, token-free logs."""
    if not _verified(user):
        raise TeamError('email_unverified', 'Verify your email before joining the team.')
    if not isinstance(token, str) or len(token) != 43:
        raise TeamError('invite_closed', 'This invite is no longer available.', 409)
    digest = hashlib.sha256(token.encode()).hexdigest()
    config = OrganizationContentConfig.objects.select_related('organization').filter(
        pillar_strategy__startup_team__invite__token_sha256=digest).first()
    if config is None:
        raise TeamError('invite_closed', 'This invite is no longer available.', 409)
    now = now or timezone.now()
    organization = config.organization
    with _locked(organization) as (config, roster):
        workspace = membership.shared_workspace(organization)
        if not (workspace or enabled()):
            raise TeamError('not_found', 'Not found.', 404)
        invitation = mapping((roster or {}).get('invite'))
        if (not roster or roster.get('frozen') or _owner(organization) is None
                or not secrets.compare_digest(invitation.get('token_sha256', ''), digest)
                or (stamp(invitation.get('expires_at')) or now) <= now
                or type(invitation.get('uses')) is not int):
            raise TeamError('invite_closed', 'This invite is no longer available.', 409)
        if workspace and membership.has_membership(user, workspace):
            return {'status': 'joined', 'companyId': str(workspace.pk)}
        if invitation['uses'] >= 5:
            raise TeamError('invite_closed', 'This invite is no longer available.', 409)
        if not workspace and (_member(roster, user) or roster['owner_user_id'] == user.pk):
            return {'status': 'joined'}
        _rate(user, organization, invite=True, now=now)
        if workspace:
            issued_at = stamp(invitation.get('created_at'))
            inviter = User.objects.filter(pk=invitation.get('created_by_user_id')).first()
            if (not issued_at or not membership.has_membership(inviter, workspace)
                    or StartupMembership.objects.filter(company=workspace, user=user, removed_at__gte=issued_at).exists()):
                raise TeamError('invite_closed', 'This invite is no longer available.', 409)
            member, created = _admit_shared(workspace, user, source='invite_link', actor=inviter, now=now)
        else:
            member, created = _join(roster, user, state='active', via='invite_link', actor=None, now=now)
        if created:
            invitation['uses'] += 1
            _save(config, roster)
            _notify('notify_member_joined', organization, user)
            logger.info('startup_team_invite_joined member_id=%s', member.pk if workspace else member['memberId'])
    return {'status': 'joined', 'companyId': str(workspace.pk)} if workspace else {'status': 'joined'}


def team_payload(*, organization, user, company=None):
    """Owners see management details; members see first names only."""
    if not _valid_user(user):
        raise TeamError('not_found', 'Not found.', 404)
    now = timezone.now()
    with _locked(organization) as (_, roster):
        workspace = membership.shared_workspace(organization)
        if workspace:
            _manage(user, organization, roster)
        elif not enabled():
            raise TeamError('not_found', 'Not found.', 404)
        owner = _owner(organization)
        manage = bool(workspace) or bool(_valid_user(user) and owner == user.pk and not (roster or {}).get('frozen'))
        if not manage and not _member(roster, user):
            raise TeamError('not_found', 'Not found.', 404)
        ids = {row.get('user_id') for row in (roster or {}).get('members', [])}
        ids.update(row.get('user_id') for row in (roster or {}).get('requests', []) if manage)
        users = {u.pk: u for u in User.objects.filter(pk__in=ids, is_active=True)}
        members = []
        for row in (roster or {}).get('members', []):
            person = users.get(row['user_id'])
            if person is None:
                continue
            item = {'memberId': row['memberId'], 'firstName': person.first_name or '', 'role': 'member'}
            if not manage and person.pk == user.pk:
                item["isYou"] = True
            if manage:
                item.update(email=person.email, state=row['state'], rights=row['rights'], joinedAt=row['joined_at'])
            members.append(item)
        if workspace:
            members = [
                {'memberId': str(row.pk), 'firstName': row.user.first_name, 'email': row.user.email,
                 'role': 'member', 'state': 'active', 'rights': {'publish': True, 'billing': True},
                 'joinedAt': row.joined_at.isoformat(), 'isYou': row.user_id == user.pk}
                for row in membership.active_memberships(workspace).select_related('user').order_by('joined_at', 'id')
            ]
        requests = [{'requestId': row['request_id'], 'firstName': users[row['user_id']].first_name or '',
            'email': users[row['user_id']].email, 'createdAt': row['created_at'], 'expiresAt': row['expires_at']}
            for row in (roster or {}).get('requests', []) if manage and row['user_id'] in users
            and row.get('state') == 'pending' and (stamp(row.get('expires_at')) or now) > now]
        payload = {'members': members, 'requests': requests, 'canManage': manage}
        if workspace:
            payload['accessPolicy'] = 'shared'
        if manage and company and VibeRaisingCompany.objects.filter(pk=company.pk, organization=organization,
                                                                    email_invites_enabled=True).exists():
            from .startup_email_invitations import pending, sending_enabled
            payload.update(invitationMode='email', canSendInvitations=sending_enabled(), invitations=pending(company))
        elif manage:
            invitation = mapping((roster or {}).get('invite'))
            payload['invite'] = {'active': bool(invitation and (stamp(invitation.get('expires_at')) or now) > now
                and invitation.get('uses', 5) < 5), 'expiresAt': invitation.get('expires_at')}
        return payload


def freeze_for_offboard(organization, user):
    """Freeze the pin and report whether members still require retained reads."""
    if getattr(getattr(organization, '_state', None), 'adding', True):
        return False
    with _locked(organization) as (config, roster):
        if roster is None or roster.get('owner_user_id') != user.pk:
            return False
        if not roster.get('frozen'):
            from .startup_email_invitations import revoke_open
            revoke_open(organization, timezone.now())
            roster['frozen'] = True
            _history(roster, 'owner_left', user, user, timezone.now())
            _save(config, roster)
        return any(row.get('state') in {'active', 'unconfirmed'} for row in roster.get('members', []))


def member_companies(user):
    """List member startup descriptors separately from the caller's own rows."""
    if not enabled() or not _valid_user(user):
        return []
    rows = []
    for config in _my_rosters(user).exclude(
            organization__founder_companies__membership_policy=VibeRaisingCompany.SHARED_ACCESS
    ).exclude(organization__founder_companies__closed_at__isnull=False).select_related('organization').order_by('pk'):
        if mapping(mapping(config.pillar_strategy).get("startup_profile_details")).get("researchDraft"):
            continue
        roster = _roster(config)
        rights = _rights(user, config.organization, roster)
        saved = mapping((roster or {}).get('company'))
        if not rights or not saved.get('id'):
            continue
        company = VibeRaisingCompany.objects.filter(organization=config.organization, pk=saved['id']).first()
        if not company and not roster.get('frozen'):
            continue
        rows.append({'id': saved['id'], 'name': company.name if company else saved.get('name', ''),
            'domain': company.domain if company else saved.get('domain', ''),
            'role': 'member', 'rights': {'publish': 'publish' in rights, 'billing': 'spend_startup_points' in rights},
            'state': 'frozen' if roster.get('frozen') else _member(roster, user)['state']})
    return rows


def member_company_ids(user):
    """The ids of the same startups, read without holding any of them. Every look at the profile asks for this."""
    if not enabled() or not _valid_user(user):
        return []
    rosters = _my_rosters(user).exclude(
        organization__founder_companies__membership_policy=VibeRaisingCompany.SHARED_ACCESS
    ).exclude(organization__founder_companies__closed_at__isnull=False).exclude(
        pillar_strategy__startup_profile_details__researchDraft=True,
        pillar_strategy__startup_profile_details__researchDraft__isnull=False,
    ).order_by('pk').values_list(f'pillar_strategy__{KEY}', flat=True)
    saved = [mapping(roster.get('company')) for roster in map(mapping, rosters) if roster.get('version') == 1 and _member(roster, user)]
    return [company['id'] for company in saved if company.get('id')]


def run_team_request_sweep(now=None, limit=None):
    """Expire seven-day requests and queue one 72-hour unanswered alert each."""
    if not enabled():
        return {'status': 'disabled'}
    now = now or timezone.now()
    rows = OrganizationContentConfig.objects.filter(pillar_strategy__has_key=KEY).select_related('organization').order_by('pk')[:limit or 500]
    summary = {'expired': 0, 'alerted': 0}
    from content_factory.founder_journey_alerts import queue_founder_journey_alert
    for row in rows:
        with _locked(row.organization) as (config, roster):
            if roster is None:
                continue
            for request in roster['requests']:
                if request['state'] != 'pending':
                    continue
                if (stamp(request.get('expires_at')) or now) <= now:
                    request['state'] = 'expired'
                    _history(roster, 'expired', None, request['user_id'], now)
                    summary['expired'] += 1
                elif not request.get('alerted_at') and (stamp(request.get('created_at')) or now) <= now - timedelta(hours=72):
                    queue_founder_journey_alert(organization=row.organization, alert_reason='join_request_unanswered',
                        slot=request['request_id'], details={'request_id': request['request_id']})
                    request['alerted_at'] = now.isoformat()
                    summary['alerted'] += 1
            _save(config, roster)
    return summary


def current_publisher(user, organization):
    """Read current grants without locking parents from a website worker lease."""
    if not _valid_user(user):
        return False
    workspace = membership.shared_workspace(organization)
    if workspace:
        return membership.has_membership(user, workspace)
    roster = _roster(_config(organization))
    if _owner(organization) == user.pk:
        return not roster or not roster.get("frozen")
    return enabled() and "publish" in _rights(user, organization, roster)
