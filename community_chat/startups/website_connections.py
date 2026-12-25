"""Website authorization status, separate from sources included in Pulse."""
from django.conf import settings

from content_factory.google_baseline import google_connection_has_baseline_scope
from content_factory.models import OrganizationContentConfig
from integrations.services.external_connectors import google_connection_for_org, is_provider_configured
from integrations.services.github_installations import user_github_installations


def _github(user, organization, configured):
    """Whether GitHub lets us in, as (status, whose GitHub it is, what is left to do)."""
    config = OrganizationContentConfig.objects.filter(organization=organization).first() if organization else None
    website = config.website_connection if config else None
    if website and website.state == website.State.REVOKED:
        return "needs_action", website.github_repo.split("/")[0], "Your GitHub connection doesn't work any more. Connect GitHub again."
    if website and website.state != website.State.DISCONNECTED:
        return "connected", website.github_repo.split("/")[0], None
    if organization and (installations := user_github_installations(user)):
        return "connected", installations[0].github_user_name or installations[0].account_login, "Choose your website's code on the website page."
    if not organization:
        return "unavailable", None, "Add your startup website in Startup details first."
    return ("not_connected", None, None) if configured else ("unavailable", None, "GitHub is not available yet.")


def website_connection_sources(user, company):
    """Project the selected startup's saved account state without claiming access."""
    organization = company.organization
    google = google_connection_for_org(user, organization) if organization else None
    google_ready = google_connection_has_baseline_scope(google)
    google_configured = is_provider_configured("gmail")
    github_configured = bool(getattr(settings, "GITHUB_OAUTH_CLIENT_ID", "")
        and getattr(settings, "GITHUB_OAUTH_CLIENT_SECRET", ""))
    github_status, github_account, github_warning = _github(user, organization, github_configured)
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
            "configured": github_configured, "canConnect": bool(github_configured and organization),
            "status": github_status, "accountLabel": github_account or None, "warning": github_warning},
    ]
