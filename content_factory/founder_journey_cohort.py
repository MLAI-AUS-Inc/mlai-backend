"""The marker that the founder journey keeps on a startup, and what the apps are told about it.

Every startup has the same My startup. The marker lives in ``OrganizationContentConfig.pillar_strategy`` under
``founder_journey`` (no table of its own). It holds what a startup's journey has to remember: the press that created it
and the return from GitHub. In some startups from before 2027 its ``cohort`` says ``legacy``, and it still holds
``publishAutomatically``, ``setupApproval`` and ``ownerClickRequired``. Nothing reads those any more.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime


MARKER_KEY = "founder_journey"
FIRST_PROFILE_KEY = "founder_first_profile"
MARKER_VERSION = 1
NEW_JOURNEY = "new_journey"
CREATE_KEY_WINDOW_HOURS = 24


def _domain(organization) -> str:
    return str(getattr(organization, "domain", "") or "").strip().lower()


# ---------------------------------------------------------------------------
# Marker storage


def _config_for(organization, config=None):
    if config is not None:
        return config
    from .models import OrganizationContentConfig
    if organization is None or not getattr(organization, "pk", None):
        return None
    return OrganizationContentConfig.objects.filter(organization_id=organization.pk).first()


def _raw_marker(config):
    strategy = getattr(config, "pillar_strategy", None)
    if not isinstance(strategy, dict):
        return None
    marker = strategy.get(MARKER_KEY)
    return marker if isinstance(marker, dict) else None


def _marker_for(organization, config=None):
    """Re-read only the live marker, never the repository payloads beside it."""
    if config is not None:
        return _raw_marker(config)
    if organization is None or not getattr(organization, "pk", None):
        return None
    from .models import OrganizationContentConfig
    # Never the organisation's relation cache: it can be older than the marker.
    marker = OrganizationContentConfig.objects.filter(organization_id=organization.pk).values_list(
        f"pillar_strategy__{MARKER_KEY}", flat=True).first()
    return marker if isinstance(marker, dict) else None


def _valid(marker) -> bool:
    return (isinstance(marker, dict) and type(marker.get("version")) is int
            and marker.get("version") == MARKER_VERSION)


def read_marker(organization, config=None):
    """The raw ``founder_journey`` marker dict, or None. It does not ask whether the marker is a valid one."""
    marker = _marker_for(organization, config)
    return deepcopy(marker) if marker is not None else None


def _now_iso(now=None) -> str:
    return (now or timezone.now()).isoformat()


def _base_marker(assigned_by, *, now=None) -> dict:
    return {
        "version": MARKER_VERSION,
        "cohort": NEW_JOURNEY,
        "assignedAt": _now_iso(now),
        "assignedBy": assigned_by,
        "createKeySha256": None,
        "createdCompanyId": None,
        "githubReturn": None,
    }


class _EmptyConfigType:
    """A stand-in config with no strategy, for predicates on an org without a config row."""
    pillar_strategy: dict = {}
    article_system: dict = {}


_EmptyConfig = _EmptyConfigType()


def _locked_config(organization, *, create: bool):
    """The organisation's config row, locked for update (inside an atomic block).

    It locks the ``Organization`` row first, as every other ``pillar_strategy``
    writer does (the Content Factory strategy sync, catalogue edits, the
    article voice), so a marker write and a strategy merge never interleave
    and neither loses the other's keys.
    """
    from organizations.models import Organization
    from .models import OrganizationContentConfig
    Organization.objects.select_for_update().only("pk").get(pk=organization.pk)
    config = OrganizationContentConfig.objects.select_for_update().filter(organization_id=organization.pk).first()
    if config is None and create:
        OrganizationContentConfig.objects.get_or_create(organization_id=organization.pk)
        config = OrganizationContentConfig.objects.select_for_update().get(organization_id=organization.pk)
    return config


def _save_marker(config, marker) -> None:
    strategy = deepcopy(config.pillar_strategy) if isinstance(config.pillar_strategy, dict) else {}
    strategy[MARKER_KEY] = marker
    config.pillar_strategy = strategy
    config.save(update_fields=["pillar_strategy", "updated_at"])


# ---------------------------------------------------------------------------
# Writers


def update_marker(organization, *, github_return):
    """Remember in a startup's marker how its founder came back from GitHub, and return the marker.

    Every other ``pillar_strategy`` key stays as it is. A startup without a
    marker (or without a config row) gets one first.
    """
    if organization is None or not getattr(organization, "pk", None):
        return None
    with transaction.atomic():
        config = _locked_config(organization, create=False)
        config = config or _locked_config(organization, create=True)
        marker = _raw_marker(config)
        marker = deepcopy(marker) if _valid(marker) else {**(marker or {}), **_base_marker("first_use")}
        marker["githubReturn"] = deepcopy(github_return)
        _save_marker(config, marker)
        return deepcopy(marker)


def mark_created(organization, *, company_id, create_key_sha256=None) -> None:
    """Remember the press that created this startup. A startup that already has a marker keeps its own."""
    with transaction.atomic():
        config = _locked_config(organization, create=True)
        marker = _raw_marker(config)
        if not _valid(marker):
            fresh = _base_marker("create")
            fresh["createKeySha256"] = create_key_sha256 or None
            fresh["createdCompanyId"] = str(company_id) if company_id else None
            _save_marker(config, {**(marker or {}), **fresh})


def find_company_for_create_key(profile, key_sha256, *, within_hours=CREATE_KEY_WINDOW_HOURS):
    """The founder profile's company whose create marker carries ``key_sha256`` within the window, else None."""
    from founder_tools.models import VibeRaisingCompany
    from .models import OrganizationContentConfig
    if profile is None or not key_sha256:
        return None
    companies = list(VibeRaisingCompany.objects.filter(profile=profile, organization__isnull=False)
                     .select_related("organization"))
    if not companies:
        return None
    configs = {config.organization_id: config for config in
               OrganizationContentConfig.objects.filter(organization_id__in=[c.organization_id for c in companies])}
    cutoff = timezone.now() - timedelta(hours=within_hours)
    matches = []
    for company in companies:
        marker = _raw_marker(configs.get(company.organization_id))
        if not _valid(marker) or marker.get("createKeySha256") != key_sha256:
            continue
        created_for = marker.get("createdCompanyId")
        if created_for and str(created_for) != str(company.pk):
            continue
        assigned = parse_datetime(str(marker.get("assignedAt") or ""))
        if assigned is None or timezone.is_naive(assigned) or assigned < cutoff:
            continue
        matches.append((assigned, company))
    return max(matches, key=lambda item: item[0])[1] if matches else None


# ---------------------------------------------------------------------------
# What the apps are told


def public_payload(user):
    """The company bootstrap's ``founderJourney`` object.

    Released apps still read ``cohort`` and ``optInAvailable`` from it.
    """
    return {
        "version": 1,
        "contractVersion": 2,
        "cohort": NEW_JOURNEY,
        "optInAvailable": False,
        "staffView": bool(getattr(user, "is_staff", False)),
        "copyReadyBeforeVerification": True,
    }


def _open_to(user):
    """Every startup ``user`` can open: the ones they made, the shared ones, and those whose founder invited them."""
    from founder_tools.membership import companies_for_user
    from founder_tools.startup_team import member_company_ids
    return [*companies_for_user(user).values_list("pk", flat=True), *member_company_ids(user)]


def account_payload(user):
    """The founder profile's ``founderJourney`` object.

    ``companies`` lists every startup this account can open, a team member's
    too: a released app takes a startup that is missing from it for one with
    the older screens.
    """
    companies = _open_to(user)
    return {
        "version": 1,
        **({"contractVersion": 2} if companies else {}),
        "newStartupCohort": NEW_JOURNEY,
        "companies": {str(pk): NEW_JOURNEY for pk in companies},
    }


# ---------------------------------------------------------------------------
# Website predicates


def organization_has_website(organization) -> bool:
    """False for an empty domain or the ``.invalid`` no-website placeholder, otherwise True."""
    domain = _domain(organization).rstrip(".")
    return bool(domain) and not domain.endswith(".invalid")


def has_connected_website(organization) -> bool:
    """True when ``website_adapter`` has a connected (not paused, revoked or disconnected) website of theirs ready."""
    from .website_models import WebsiteConnection
    return bool(getattr(organization, "pk", None)) and WebsiteConnection.objects.filter(
        organization_id=organization.pk, state=WebsiteConnection.State.CONNECTED,
        website_setup__method_version__gt=0).exists()
