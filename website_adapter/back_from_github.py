"""A founder comes back from GitHub: which repository holds their website, and the work starts by itself.

They only choose when nothing says which one it is. Connecting changes nothing in their code, so a wrong guess costs them
one press: the screen shows the repository we took, and another one can be chosen there.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence

from content_factory.website_connections import bind_website
from content_factory.website_contract import WebsiteAuthorityError
from content_factory.website_models import WebsiteConnection
from content_factory.website_repository_selection import host_config_hints, rank_repositories
from integrations.services import github_callback_reasons as github
from integrations.services.github_owner_requests import clear_request

from . import on_new_path

logger = logging.getLogger(__name__)

#: What ties a repository to the address of a website: it is given as its website on GitHub, it is in the settings for its
#: host, or it is the name of the repository.
_SURE = frozenset({"homepage_matches_domain", "domain_in_host_config", "name_matches_domain"})


def came_back(config, user, repositories: Sequence[Mapping[str, Any]], installation_id) -> str:
    """Connect the website of a founder who just let us in. ``repositories`` are all that we may see now. The answer is one
    of ``github_callback_reasons``, which the screens know: ``connected``, or why it isn't."""
    known = _connected(config)
    possible = [each for each in github.push_candidates(repositories) if not each.get("archived")]
    if known:
        found = [each for each in possible if github.same_repository(known, each)]
    else:
        found = possible if len(possible) == 1 else _surely(config.organization, possible, installation_id)
    if len(found) != 1:
        return github.MULTIPLE_REPOS if possible else github.NO_REPO
    return connect(config, user, found[0], installation_id)


def _connected(config) -> Optional[WebsiteConnection]:
    known = config.website_connection
    return known if on_new_path(known) and known.state != WebsiteConnection.State.DISCONNECTED else None


def _surely(organization, repositories: List[Mapping[str, Any]], installation_id) -> List[Mapping[str, Any]]:
    """The ones that belong to the founder's address. Files are only read when what GitHub's list says is not enough."""
    asked = [{"installationId": installation_id, **each} for each in repositories]
    about: Dict[str, Any] = {"domain": organization.domain or "", "brand": organization.name or ""}

    def sure(**known: Any) -> List[Mapping[str, Any]]:
        names = {row["fullName"] for row in rank_repositories(asked, **about, **known) if _SURE & set(row["reasons"])}
        return [each for each in repositories if each["full_name"] in names]

    return (sure() or sure(hints=host_config_hints(asked, rank_repositories(asked, **about), domain=about["domain"]))
            or github.domain_matches(about["domain"], repositories))


def connect(config, user, repository: Mapping[str, Any], installation_id) -> str:
    """This repository is their website."""
    name, known = str(repository["full_name"]).strip(), _connected(config)
    same = known is not None and github.same_repository(known, repository)
    if not same and github.repository_owned_elsewhere(config.organization, name):
        return github.OWNED_ELSEWHERE
    for last in (False, True):
        try:
            bind_website(config, user=user, repo=name, repository_id=known.repository_id if same else None)
            break
        except WebsiteAuthorityError as refused:
            fresh = not last and refused.code in github.REMINT_FAILURES
            if not fresh or not github.remint_installation_token(github.bind_installation_id(user, name, installation_id), name):
                logger.warning("website_not_connected organization=%s code=%s", config.organization_id, refused.code)
                return github.failure_reason(refused)
    config.refresh_from_db()
    clear_request(config)
    return github.CONNECTED
