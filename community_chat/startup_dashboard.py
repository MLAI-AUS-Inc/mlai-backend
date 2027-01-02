"""Read-only Dashboard facts for the signed-in founder. No workspace setup."""

import logging

from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import ValidationError

from content_factory.founder_journey import terms_out_of_date
from content_factory.models import OrganizationContentConfig
from content_factory.saved_values import mapping, stamp
from core.models import User
from founder_tools import membership, startup_team
from founder_tools.models import VibeRaisingCompany
from founder_tools.services import read_founder_profile as read_profile
from founder_tools.website_address import parse

from .onboarding import account_admission

logger = logging.getLogger(__name__)


def reporting_timezone(organization):
    """Use only the saved reporting profile. Never initialise connector settings."""
    return getattr(getattr(organization, "startup_profile", None), "reporting_timezone", None)


def _counts(user, companies):
    # Only serializer-approved companies enter here. Shared management comes
    # from active membership. A legacy roster must still pin the current user.
    shared = {row.organization_id for row in companies if row.membership_policy == row.SHARED_ACCESS}
    eligible = {row.organization_id for row in companies if row.organization_id and (
        startup_team.enabled() or row.organization_id in shared
    )}
    if not eligible:
        return {}
    now = timezone.now()
    pending = {org: {} for org in eligible}
    for org, raw in OrganizationContentConfig.objects.filter(organization_id__in=eligible).values_list(
        "organization_id", f"pillar_strategy__{startup_team.KEY}",
    ):
        roster = mapping(raw)
        if not roster:
            continue
        if roster.get("version") != 1 or (org not in shared and (
            roster.get("frozen") or roster.get("owner_user_id") != user.pk
        )):
            pending.pop(org, None)
            continue
        for row in roster.get("requests") or ():
            if (isinstance(row, dict) and row.get("state") == "pending" and row.get("request_id")
                    and type(row.get("user_id")) is int and (stamp(row.get("expires_at")) or now) > now):
                pending[org][row["user_id"]] = str(row["request_id"])
    ids = set().union(*pending.values())
    active = set(User.objects.filter(pk__in=ids, is_active=True).values_list("pk", flat=True)) if ids else set()
    # A different request at the same count must be visible. Do not return
    # applicant identities or reusable request IDs to the dashboard.
    result = {}
    for org, people in pending.items():
        requests = sorted(people[uid] for uid in active.intersection(people))
        result[org] = {"pendingRequests": len(requests)}
        if requests:
            version = salted_hmac("dashboard.startup.requests", repr((user.pk, org, requests)), algorithm="sha256")
            result[org]["pendingRequestsVersion"] = version.hexdigest()
    return result


def _website(row):
    raw = row.get("publicUrl", row.get("domain") or row.get("organizationDomain"))
    try:
        address = parse(raw).url if raw else ""
    except (ValidationError, ValueError):
        address = ""
    revision = row.get("websiteRevision", 0)
    return {"publicUrl": address, "websiteRevision": revision if type(revision) is int and revision >= 0 else 0}


def dashboard_payload(user, companies, profile_rows=()):
    """Project the same filtered rows as FounderProfileSerializer, never client-supplied IDs."""
    from roo.cybertest_entry_views import dashboard_security_companies

    admission = account_admission(user)
    available = dashboard_security_companies(user, companies) if admission.chat else set()
    pending = _counts(user, companies)
    shared = [row for row in companies if row.membership_policy == VibeRaisingCompany.SHARED_ACCESS]
    # Same ordering as organization_owner_user_id. Resolve every shared
    # owner and leave permission together, without a query per company.
    owners, can_leave = {}, set()
    people = (membership.active_memberships_of(shared).order_by("company_id", "joined_at", "id")
              .values_list("company_id", "user_id")) if shared else ()
    for company_id, member_id in people:
        if company_id in owners:
            can_leave.add(company_id)
        else:
            owners[company_id] = member_id
    websites = {str(row["id"]): _website(row) for row in profile_rows}
    facts = {}
    for row in companies:
        # A legacy row is already owner-filtered by the profile. A shared
        # teammate can manage membership without owning website confirmation.
        owner = (owners.get(row.pk) if row.membership_policy == row.SHARED_ACCESS
                 else row.profile.user_id if row.profile_id else None)
        entry = {"securityAvailable": row.pk in available, "canLeave": row.pk in can_leave,
                 "canConfirmWebsite": bool(row.organization_id and not row.closed_at and owner == user.pk)}
        entry.update(websites.get(str(row.pk), {}))
        if row.organization_id in pending:
            entry.update(pending[row.organization_id])
        if admission.chat and (zone := reporting_timezone(row.organization)):
            entry["reportingTimezone"] = zone
        facts[str(row.pk)] = entry
    return {
        "version": 1, "passiveJourney": True, "termsReviewRequired": terms_out_of_date(user),
        "communityAvailable": admission.chat, "companies": facts,
    }


def _current_site(config, payload, *, baseline_domain=None):
    from founder_tools.profile_fields import PROFILE_KEY
    from founder_tools.website_address import site_scope
    details = mapping(mapping(getattr(config, "pillar_strategy", None)).get(PROFILE_KEY))
    if not details.get("websiteRevision"):
        return baseline_domain is None or "publicUrl" not in details or bool(details.get("publicUrl"))
    scope = site_scope(config)
    return bool(scope and scope == mapping(payload).get("startup_website_scope")
                and (baseline_domain is None or baseline_domain == scope["domain"]))


def _idea_search(company, user):
    """Roo looking for ideas, or the ideas that wait to be picked. Never in the way of the rest of the Dashboard."""
    from content_factory.idea_search import under_way
    from founder_tools.models import VibeRaisingProfile
    from founder_tools.services import FounderCompanyContext
    try:
        profile = VibeRaisingProfile.objects.filter(user=user).first()
        found = under_way(FounderCompanyContext(profile=profile, company=company, organization=company.organization), user)
    except Exception:
        logger.warning("startup_dashboard_idea_search_unavailable company=%s", company.pk, exc_info=True)
        return None
    return found[0] if found else None


def task_summary(company, user=None):
    """Selected-company hints only. Never invoke marketing setup or return a full campaign."""
    from content_factory.discovery_handoff import pending_selection
    from content_factory.vibe_marketing_views import _baseline_is_fresh, _latest_baseline_snapshot

    result = {"company": {"id": str(company.pk)}, "pendingTopicSelection": None, "websiteBaseline": None}
    if not company.organization_id:
        return result
    config = OrganizationContentConfig.objects.filter(organization_id=company.organization_id).first()
    from founder_tools.profile_fields import PROFILE_KEY
    revision = mapping(mapping(getattr(config, "pillar_strategy", None)).get(PROFILE_KEY)).get("websiteRevision")
    if type(revision) is int and revision >= 0:
        result["websiteRevision"] = revision
    if config and (selection := pending_selection(config)):
        run, candidates = selection
        if (candidates and candidates[0].get("id")
                and _current_site(config, getattr(run, "run_request", None))):
            result["pendingTopicSelection"] = {
                "runId": str(run.run_id), "candidates": [{"id": str(candidates[0]["id"])}],
            }
    result["ideaSearch"] = _idea_search(company, user) if user is not None else None
    snapshot = _latest_baseline_snapshot(company.organization)
    if (snapshot and snapshot.collected_at and _current_site(
            config, getattr(snapshot, "raw_payload", None), baseline_domain=snapshot.domain)):
        result["websiteBaseline"] = {
            "domain": snapshot.domain,
            "collectedAt": snapshot.collected_at.isoformat(),
            "stale": not _baseline_is_fresh(snapshot),
        }
    return result
