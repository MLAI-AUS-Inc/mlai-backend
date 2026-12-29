"""Automatic private preparation requires deliberate setup and an unambiguous target."""
from __future__ import annotations

from integrations.services import github_callback_reasons as github

from . import access, authority, likely, repositories as choice
from .connecting import CantConnect, Taken


def automatic(config, user, found, *, attempt, token="", installation_id=""):
    """D1. A previous immutable target or independently hosted full address only."""
    if (attempt.get("protected") and not authority.enabled()) or (not attempt.get("deliberate") or not found.complete or not found.github_id
            or attempt.get("githubUserId", found.github_id) != found.github_id):
        return None
    address = authority.public_url(config.organization)
    if not address:
        return None
    if known := choice.linked(config):
        if (known.authorized_by_id != user.pk or not known.repository_id
                or (known.capabilities or {}).get("github_user_id") != found.github_id
                or not likely.public_address(known.site_url)
                or likely.public_address(known.site_url) != likely.public_address(address)):
            return None
        matches = [row for row in found.repositories if row["id"] == known.repository_id
                   and row["installationId"] == known.installation_id
                   and row["full_name"].casefold() == known.github_repo.casefold()
                   and row.get("default_branch") == known.branch]
    else:
        matches = [row for row in found.repositories if likely.exact_address(row, address)]
        if len(matches) != 1 or not likely.hosted_at(matches[0], address, token):
            return None
    if len(matches) != 1 or installation_id and matches[0]["installationId"] != str(installation_id):
        return None
    return matches[0]


def came_back(config, user, found, *, attempt, token="", installation_id="", callback_context=None) -> str:
    """A callback cannot prove a project's suitability or select a different startup."""
    if not found.complete or not found.repositories:
        return found.outcome
    try:
        chosen = automatic(config, user, found, attempt=attempt, token=token, installation_id=installation_id)
        if not chosen:
            return github.MULTIPLE_REPOS
        choice.take(config, user, chosen, chosen["installationId"], expected_revision=attempt["targetRevision"],
                    company_id=attempt["companyId"], attempt_id=attempt["attemptId"], callback_context=callback_context,
                    observed=attempt, grant=found.grant, automatic_match="existing" if choice.linked(config) else "github_pages")
    except Taken:
        return github.OWNED_ELSEWHERE
    except access.Unavailable:
        return github.UNAVAILABLE
    except access.NoAccess:
        return github.REPOSITORY_ACCESS
    except CantConnect as why:
        return github.STARTUP_CHANGED if why.status in (403, 409) else github.REPOSITORY_ACCESS
    return github.CONNECTED
