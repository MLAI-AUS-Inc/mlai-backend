"""Website authorization status, separate from sources included in Pulse."""
from django.conf import settings

from content_factory.google_baseline import google_connection_has_baseline_scope
from content_factory.models import OrganizationContentConfig
from integrations.services.external_connectors import google_connection_for_org, is_provider_configured
from integrations.services.github_installations import user_github_installations


def _github(user, organization, configured, website):
    """Whether GitHub lets us in, as (status, whose GitHub it is, what is left to do)."""
    if website and website.state == website.State.REVOKED:
        return "needs_action", website.github_repo.split("/")[0], "Your GitHub connection doesn't work any more. Connect GitHub again."
    if website and website.state != website.State.DISCONNECTED:
        return "connected", website.github_repo.split("/")[0], None
    if organization and (installations := user_github_installations(user)):
        from django.utils import timezone
        signed_in = next((row for row in installations if row.github_user_name and row.github_user_token_encrypted
                          and (not row.github_token_expires_at or row.github_token_expires_at > timezone.now()
                               or row.github_refresh_token_encrypted)), None)            # Renewed with the next thing we ask GitHub.
        if signed_in:
            return "needs_action", signed_in.github_user_name, "Signed in to GitHub. Choose your website project."
        return "needs_action", None, "Sign in to GitHub again to check access."
    if not organization:
        return "unavailable", None, "Add your startup website in Startup details first."
    return ("not_connected", None, None) if configured else ("unavailable", None, "GitHub is not available yet.")


def _setup_status(user, company, configured, site, fallback):
    """Share Website's status without projecting candidates or screenshots into Connections."""
    from website_adapter import authority, destination, trips
    from website_adapter.models import WebsiteSetup

    org = company.organization
    if not org:
        return False, fallback
    if not authority.protected(site):
        return configured, fallback
    if not authority.may_manage(org, user, company.pk):
        return False, ("needs_action", None, "Ask a startup manager to check the website.")
    if not authority.public_url(org):
        return False, ("needs_action", None, "Add your startup website in Startup details first.")
    attempt = trips.current(org, user, company.pk)
    if attempt.get("phase") == "waiting_owner":
        return configured, ("needs_action", attempt.get("login"), "A GitHub owner needs to approve access.")
    if attempt.get("phase") == "choose_project":
        return configured, ("needs_action", attempt.get("login"), "Choose your website project.")
    if site and site.state in (site.State.CONNECTED, site.State.PAUSED):
        setup = WebsiteSetup.objects.filter(pk=site.pk).defer("look").first()
        if warning := destination.blocker(site, setup):
            return configured, ("needs_action", fallback[1], warning)
    return configured, fallback


def website_connection_sources(user, company):
    """Project the selected startup's saved account state without claiming access."""
    organization = company.organization
    google = google_connection_for_org(user, organization) if organization else None
    google_ready = google_connection_has_baseline_scope(google)
    google_configured = is_provider_configured("gmail")
    github_configured = bool(getattr(settings, "GITHUB_OAUTH_CLIENT_ID", "")
        and getattr(settings, "GITHUB_OAUTH_CLIENT_SECRET", ""))
    config = OrganizationContentConfig.objects.filter(organization=organization).first() if organization else None
    site = config.website_connection if config else None
    can_connect, (github_status, github_account, github_warning) = _setup_status(
        user, company, github_configured, site, _github(user, organization, github_configured, site))
    page = None
    if site:
        from website_adapter import authority, directory_page, publishing
        if authority.protected(site) and authority.may_manage(organization, user, company.pk):
            website = publishing.Website(organization)
            page = directory_page.status(website, may=publishing.may_publish(user, organization))
            if not github_warning:
                if website.standing["state"] in ("needs_you", "we_are_on_it", "cannot"):
                    github_status, github_warning = "needs_action", website.standing["words"]
                elif page:
                    github_warning = page["title"]
                elif website.standing["state"] == "getting_ready":
                    github_warning = "We’re checking a private copy of your site."
    common = {"connectMode": "oauth", "canDisconnect": False, "usableForUpdates": False,
        "enabled": False, "selected": False, "capabilities": ["website"],
        "activityWindowDays": 30, "selectionMode": "recent_activity"}
    return [
        {**common, "key": "google_search_console", "provider": "google_search_console",
            "label": "Google Search Console", "configured": google_configured,
            "canConnect": google_configured,
            "status": "connected" if google_ready else "not_connected" if google_configured else "unavailable",
            "accountLabel": google.google_email if google else None,
            "warning": None if google_configured else "Google Search Console is not available yet."},
        {**common, "key": "github", "provider": "github", "label": "GitHub",
            **({"pageStatus": page} if page else {}),
            "configured": github_configured, "canConnect": can_connect,
            "status": github_status, "accountLabel": github_account or None, "warning": github_warning},
    ]
