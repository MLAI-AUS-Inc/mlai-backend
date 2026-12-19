"""GitHub access for a website review must never opt a founder into setup."""
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

from django.conf import settings

PATH = "/my-startup/settings/website"


def requested(value):
    """Recognize the review handoff even when the URL is malformed."""
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return PATH in value
    query = parse_qs(parts.query, keep_blank_values=True)
    return parts.path.rstrip("/") == PATH and ("operation" in query or "view" in query)


def review_return(value, company_id):
    """Reconstruct only the two canonical destinations on the trusted Chat origin."""
    if not requested(value) or len(value) > 2000:
        return None
    try:
        company = str(UUID(str(company_id)))
        query = parse_qs(urlsplit(value).query)
        target = {"company_id": company, "view": query["view"][0]}
        if target["view"] == "removal":
            target["operation"] = str(UUID(query["operation"][0]))
        elif target["view"] != "move":
            return None
    except (KeyError, ValueError):
        return None
    path = PATH + "?" + urlencode(target)
    origin = settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip("/")
    return path if value in (path, origin + path) else None


def scope(path, company, user):
    """Fence the one-use authorization to the current owner and website generation."""
    from content_factory.models import OrganizationContentConfig
    from content_factory.website_removal_manifest import binding

    if not company or not user or not user.is_active or not review_return(path, company.pk):
        return None
    config = OrganizationContentConfig.objects.select_related("website_connection").filter(
        organization_id=company.organization_id).first()
    site = config and config.website_connection
    if (not site or site.organization_id != company.organization_id or site.authorized_by_id != user.pk
            or not site.repository_id or not site.installation_id):
        return None
    query = parse_qs(urlsplit(path).query)
    operation = query.get("operation", [None])[0]
    if operation:
        op = site.operations.filter(pk=operation, generation=site.generation, action="remove-articles",
            state="needs_access", payload__company_id=str(company.pk),
            payload__requested_by_user_id=str(user.pk)).first()
        if not op or op.payload.get("submitted") or op.payload.get("binding") != binding(site):
            return None
    elif site.state != "connected":
        return None
    return {"site": str(site.pk), "generation": site.generation, "revision": site.configuration_version,
            "operation": operation, "installation": str(site.installation_id), "repository": site.repository_id}


def finish(flow, user, installation_id, repos, github_login):
    """Verify the grant. Never change a website, its stored tokens, or the review."""
    from integrations.services import github_callback_reasons as reasons
    from integrations.services.github_installations import upsert_github_installation, user_github_installations

    expected = flow.oauth_state.chat_context.get("website_grant")
    if not expected or expected != scope(flow.oauth_state.return_url, flow.company, user):
        return reasons.STARTUP_CHANGED
    if not installation_id or not repos or not all(isinstance(repo, dict) for repo in repos):
        return reasons.NO_REPO
    if expected["operation"]:
        # A removal cannot create a reusable installation grant for other startups.
        # A fresh, explicit check from Chat re-authorizes this one request only.
        if (str(installation_id) != expected["installation"]
                or not any(repo.get("id") == expected["repository"] for repo in repos)
                or not any(str(inst.installation_id) == expected["installation"]
                           for inst in user_github_installations(user))):
            return reasons.REPOSITORY_ACCESS
    else:
        # A move needs the founder's repository picker, never an automatic selection.
        owner = repos[0].get("owner")
        owner = owner if isinstance(owner, dict) else {}
        if not upsert_github_installation(user=user, installation_id=installation_id,
                account_login=owner.get("login") or "", account_type=owner.get("type") or "",
                github_user_name=github_login or ""):
            return reasons.REPOSITORY_ACCESS
    return reasons.CONNECTED
