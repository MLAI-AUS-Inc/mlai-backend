"""Read-only Dashboard facts for the signed-in founder. No workspace setup."""

from django.db.models import Count
from django.utils import timezone

from content_factory.founder_journey import terms_out_of_date
from content_factory.models import OrganizationContentConfig
from content_factory.saved_values import mapping, stamp
from core.models import User
from founder_tools import membership, startup_team
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile

from .onboarding import account_admission


def read_profile(user):
    """A read before first creation must not reconcile Slack or create a founder."""
    return VibeRaisingProfile.objects.filter(user=user).first() or VibeRaisingProfile(
        user=user, role=VibeRaisingProfile.ROLE_FOUNDER,
    )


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
    pending = {org: set() for org in eligible}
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
                pending[org].add(row["user_id"])
    ids = set().union(*pending.values())
    active = set(User.objects.filter(pk__in=ids, is_active=True).values_list("pk", flat=True)) if ids else set()
    return {org: len(active & people) for org, people in pending.items()}


def dashboard_payload(user, companies):
    """Project the same filtered rows as FounderProfileSerializer, never client-supplied IDs."""
    from roo.cybertest_entry_views import dashboard_security_companies

    admission = account_admission(user)
    available = dashboard_security_companies(user, companies) if admission.chat else set()
    pending = _counts(user, companies)
    shared = [row for row in companies if row.membership_policy == VibeRaisingCompany.SHARED_ACCESS]
    can_leave = set(membership.active_memberships_of(shared).values("company_id")
                    .annotate(people=Count("pk")).filter(people__gt=1)
                    .values_list("company_id", flat=True)) if shared else set()
    facts = {}
    for row in companies:
        entry = {"securityAvailable": row.pk in available, "canLeave": row.pk in can_leave}
        if row.organization_id in pending:
            entry["pendingRequests"] = pending[row.organization_id]
        if admission.chat and (zone := reporting_timezone(row.organization)):
            entry["reportingTimezone"] = zone
        facts[str(row.pk)] = entry
    return {
        "version": 1, "termsReviewRequired": terms_out_of_date(user),
        "communityAvailable": admission.chat, "companies": facts,
    }


def task_summary(company):
    """Selected-company hints only. Never invoke marketing setup or return a full campaign."""
    from content_factory.discovery_handoff import pending_selection
    from content_factory.vibe_marketing_views import _baseline_is_fresh, _latest_baseline_snapshot

    result = {"company": {"id": str(company.pk)}, "pendingTopicSelection": None, "websiteBaseline": None}
    if not company.organization_id:
        return result
    config = OrganizationContentConfig.objects.filter(organization_id=company.organization_id).first()
    if config and (selection := pending_selection(config)):
        run, candidates = selection
        if candidates and candidates[0].get("id"):
            result["pendingTopicSelection"] = {
                "runId": str(run.run_id), "candidates": [{"id": str(candidates[0]["id"])}],
            }
    snapshot = _latest_baseline_snapshot(company.organization)
    if snapshot and snapshot.collected_at:
        result["websiteBaseline"] = {
            "domain": snapshot.domain,
            "collectedAt": snapshot.collected_at.isoformat(),
            "stale": not _baseline_is_fresh(snapshot),
        }
    return result
