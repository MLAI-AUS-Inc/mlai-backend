"""Who has the founder journey, and the marker it keeps on a startup.

Every startup has the same My startup. ``MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED`` is the one switch for all of it:
while it is off, nobody has it.

The marker lives in ``OrganizationContentConfig.pillar_strategy`` under ``founder_journey`` (no table of its own). It
holds what a startup's journey has to remember: the press that created it, the return from GitHub, "Publish
automatically" and the owner's approval of a setup. Its ``cohort`` says ``legacy`` for some startups from before
24 December 2026. Nothing reads that any more.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .p2_foundation import P2_PRIVATE_STRATEGY_KEYS

MARKER_KEY = "founder_journey"
FIRST_PROFILE_KEY = "founder_first_profile"
POSTED_ARTICLES_KEY = "founder_posted_articles"
# pillar_strategy keys owned by the founder journey. A Content Factory
# strategy sync must never drop them and workers must never see them.
# P2 adds its own bookkeeping keys (self-heal counters, the startup team, founder
# notices; IF-P2-28), which are stripped the same way.
PRIVATE_STRATEGY_KEYS = (MARKER_KEY, FIRST_PROFILE_KEY, POSTED_ARTICLES_KEY, *P2_PRIVATE_STRATEGY_KEYS)

MARKER_VERSION = 1
NEW_JOURNEY = "new_journey"
CREATE_KEY_WINDOW_HOURS = 24

_UNSET = object()


# ---------------------------------------------------------------------------
# Settings


def v2_enabled() -> bool:
    """True when ``MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED`` is on."""
    return bool(getattr(settings, "MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED", False))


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
        "publishAutomatically": None,
        "setupApproval": None,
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
# Who has it


def is_new_journey(organization, config=None) -> bool:
    """Whether this startup has the founder journey: every saved one does, while the switch is on."""
    return v2_enabled() and bool(getattr(organization, "pk", None))


# ---------------------------------------------------------------------------
# Writers


def update_marker(organization, *, github_return=_UNSET, publish_automatically=_UNSET,
                  owner_click_required=_UNSET, setup_approval=_UNSET):
    """Merge the allowlisted keys into a startup's marker, and return it.

    Only ``githubReturn``, ``publishAutomatically``, ``ownerClickRequired``
    and ``setupApproval`` change; every other ``pillar_strategy`` key stays as
    it is. A startup without a marker (or without a config row) gets one
    first. While the switch is off only a startup that has a marker is
    written to; for any other this does nothing and returns None.
    """
    updates = {key: value for key, value in (
        ("githubReturn", github_return), ("publishAutomatically", publish_automatically),
        ("ownerClickRequired", owner_click_required), ("setupApproval", setup_approval),
    ) if value is not _UNSET}
    if organization is None or not getattr(organization, "pk", None):
        return None
    with transaction.atomic():
        config = _locked_config(organization, create=False)
        if not _valid(_raw_marker(config)) and not is_new_journey(organization):
            return None
        config = config or _locked_config(organization, create=True)
        marker = _raw_marker(config)
        marker = deepcopy(marker) if _valid(marker) else {**(marker or {}), **_base_marker("first_use")}
        marker.update(deepcopy(updates))
        _save_marker(config, marker)
        return deepcopy(marker)


def mark_created(organization, *, company_id, create_key_sha256=None) -> None:
    """Remember the press that created this startup. A startup that already has a marker keeps its own."""
    if not is_new_journey(organization):
        return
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
    """The company bootstrap's ``founderJourney`` object, or None while the switch is off.

    The released apps still read ``cohort`` and ``optInAvailable`` from it.
    """
    if not v2_enabled():
        return None
    return {
        "version": 1,
        "contractVersion": 2,
        "cohort": NEW_JOURNEY,
        "optInAvailable": False,
        "staffView": bool(getattr(user, "is_staff", False)),
        "copyReadyBeforeVerification": bool(
            getattr(settings, "ARTICLES_COPY_READY_BEFORE_VERIFICATION_ENABLED", False)),
    }


def _open_to(user):
    """Every startup ``user`` can open: the ones they made, the shared ones, and those whose founder invited them."""
    from founder_tools.membership import companies_for_user
    from founder_tools.startup_team import member_company_ids
    return [*companies_for_user(user).values_list("pk", flat=True), *member_company_ids(user)]


def account_payload(user):
    """The founder profile's ``founderJourney`` object, or None while the switch is off.

    ``companies`` lists every startup this account can open, a team member's
    too: a released app takes a startup that is missing from it for one with
    the older screens.
    """
    if not v2_enabled():
        return None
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
    """True when a connected (not paused, revoked or disconnected) website has a verified target, or is one that
    ``website_adapter`` looks after and has ready."""
    from .website_models import WebsiteConnection
    if organization is None or not getattr(organization, "pk", None):
        return False
    # Only a target of the connection's current generation counts: a reconnect
    # bumps the generation and leaves the old generation's verified targets.
    connected = WebsiteConnection.objects.filter(organization_id=organization.pk, state=WebsiteConnection.State.CONNECTED)
    return connected.filter(Q(website_setup__method_version__gt=0) | Q(
        website_setup=None, targets__generation=F("generation"), targets__verified_at__isnull=False)).exists()
