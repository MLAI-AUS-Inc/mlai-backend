"""Authority for changing a website, independent of the right to publish articles."""
from __future__ import annotations

from django.conf import settings
from django.db import connection as db

from content_factory.models import OrganizationContentConfig
from founder_tools.profile_fields import PROFILE_KEY

from .presentation import method_digest


def enabled() -> bool:
    return getattr(settings, "WEBSITE_GITHUB_CONNECTION_V1", False)


def protected(connection) -> bool:
    """Rollback may stop new enrolment, never remove an existing publication fence."""
    return enabled() or bool(connection and getattr(connection, "capabilities", {}).get("github_v1"))


def may_manage(organization, user, company_id=None) -> bool:
    """Use the same active shared membership or legacy ownership as MyStartupAccess."""
    from django.contrib.auth import get_user_model
    from django.db.models import Exists
    from founder_tools.membership import companies_for_user
    from founder_tools.services import user_may_use_organization

    if not organization or not getattr(user, "is_active", False):
        return False
    # The request's user instance can predate deactivation during provider I/O.
    active = get_user_model().objects.filter(pk=user.pk, is_active=True)
    companies = companies_for_user(user).filter(Exists(active), organization=organization)
    if company_id:
        companies = companies.filter(pk=company_id)
    return companies.exists() and user_may_use_organization(user, organization)


def require_manager(organization, user, company_id=None):
    from .connecting import CantConnect

    if not may_manage(organization, user, company_id):
        raise CantConnect("Ask a startup manager to connect this website.", 403)


def _profile(organization):
    profile = OrganizationContentConfig.objects.filter(organization=organization).values_list(
        f"pillar_strategy__{PROFILE_KEY}", flat=True).first()
    return profile if isinstance(profile, dict) else {}


def public_url(organization) -> str:
    """Use the complete address saved by startup intake, including shared-host subpaths."""
    from .connecting import CantConnect, _public

    address = _profile(organization).get("publicUrl", organization.domain)
    if not isinstance(address, str) or not address or address.lower().endswith(".invalid"):
        return ""
    try:
        return _public(address)
    except CantConnect:
        return ""


def address_changed(connection) -> bool:
    """The last reviewed profile may differ from an explicit publishing address."""
    if not protected(connection):
        return False
    public = public_url(connection.organization)
    previous = (connection.capabilities or {}).get("github_profile_url")
    if previous is None:
        previous = connection.site_url or public
        if previous and "://" not in previous:
            previous = "https://" + previous
    return not public or public != previous.rstrip("/")


def revision(connection, organization=None) -> str:
    """Bind a decision to the profile, person, provider grant and explicit site choices."""
    org = connection.organization if connection else organization
    profile = _profile(org)
    target = {"company": str(org.pk), "domain": org.domain, "url": profile.get("publicUrl"),
              "profile": profile.get("websiteRevision", 0)}
    if connection:
        target.update({
            "id": str(connection.pk), "generation": connection.generation, "version": connection.configuration_version,
            "actor": str(connection.authorized_by_id), "installation": connection.installation_id,
            "repo": connection.repository_id, "name": connection.github_repo, "state": connection.state,
            "requested": connection.site_url, "folder": connection.app_root, "branch": connection.branch,
            "rootChosen": bool((connection.capabilities or {}).get("folder_chosen")),
        })
    return method_digest(target)


def target_revision(organization) -> str:
    from .publishing import connection_of

    return revision(connection_of(organization), organization)


def lock_repository(repo_id: int, name: str) -> None:
    """Postgres serialises even first claims without a connection row. SQLite serialises writers."""
    if db.vendor == "postgresql":
        with db.cursor() as cursor:
            for key in (f"website:id:{repo_id}", f"website:name:{name.casefold()}"):
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [key])


def remember(connection, *, folder_chosen=None, paused=None, address_reviewed=False):
    caps = dict(connection.capabilities or {})
    if enabled():
        caps["github_v1"] = True
    if address_reviewed and (enabled() or caps.get("github_v1")):
        caps["github_profile_url"] = public_url(connection.organization)
    if folder_chosen is not None:
        caps["folder_chosen"] = folder_chosen
    if paused is not None:
        caps["paused_before_loss"] = paused
    connection.capabilities = caps


def assert_current(organization, expected: str) -> None:
    from .connecting import CantConnect

    if expected and target_revision(organization) != expected:
        raise CantConnect("Your website changed. Review it again before continuing.")
