"""A founder comes back from GitHub: which repository holds their website, and the work starts by itself.

They only choose when nothing says which one it is. Connecting changes nothing in their code, so a wrong guess costs them
one press: the screen shows the repository we took, and another one can be chosen there.
"""
from __future__ import annotations

import logging
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence

from content_factory.models import OrganizationContentConfig
from content_factory.website_contract import WebsiteAuthorityError
from content_factory.website_repository_selection import host_config_hints, rank_repositories
from integrations.services import github_callback_reasons as github

from . import access, comes_here, repositories as choice
from .connecting import Taken

logger = logging.getLogger(__name__)

#: What ties a repository to the address of a website: it is given as its website on GitHub, it is in the settings for its
#: host, or it is the name of the repository.
_SURE = frozenset({"homepage_matches_domain", "domain_in_host_config", "name_matches_domain"})


def came_back(config, user, repositories: Sequence[Mapping[str, Any]], installation_id) -> str:
    """Connect the website of a founder who just let us in. ``repositories`` are all that we may see now. The answer is one
    of ``github_callback_reasons``, which the screens know: ``connected``, or why it isn't."""
    if not comes_here(config.website_connection):
        return github.CONNECTED                     # The older code still takes articles off it, and its page says so.
    possible = _possible(repositories)
    found = _theirs(config, [{"installationId": installation_id, **each} for each in possible])
    if len(found) != 1:
        return github.MULTIPLE_REPOS if possible else github.NO_REPO
    return connect(config, user, found[0], installation_id)


def connect(config, user, repository: Mapping[str, Any], installation_id) -> str:
    """This repository is their website. How that went, as the return from GitHub says it."""
    try:
        choice.take(config, user, repository, installation_id)
    except Taken:
        return github.OWNED_ELSEWHERE
    except WebsiteAuthorityError as refused:
        logger.warning("website_not_connected organization=%s code=%s", config.organization_id, refused.code)
        return github.failure_reason(refused)
    return github.CONNECTED


def which_account(organization, user, *, user_token: str, **signed_in: Any) -> Optional[str]:
    """Our app is in several accounts that this founder can open, and GitHub didn't say which one they mean. All of them are
    kept, so that they can choose from everything there. The answer is the installation with the one repository that is
    surely theirs, if there is one."""
    config, _ = OrganizationContentConfig.objects.get_or_create(organization=organization)
    if not comes_here(config.website_connection):
        return None
    try:
        there = choice.shown_to(user_token)
        choice.keep(user, there, user_token=user_token, **signed_in)
        found = _theirs(config, _possible(there))
    except Exception:
        logger.exception("website_accounts_unknown organization=%s", organization.pk)
        return None
    return found[0]["installationId"] if len(found) == 1 else None


def let_in(config, login: str, repositories: Sequence[Mapping[str, Any]], installation_id) -> List[Mapping[str, Any]]:
    """The owner of an organisation said yes to a founder who had asked for us, and the founder isn't here to choose. The
    answer is the one of ``repositories`` that is theirs, if GitHub lets ``login`` change it, or nothing."""
    try:
        key = access.list_key(str(installation_id))
        known = {each["id"]: each for each in access.listed(key, "installation/repositories", "repositories")}
        # GitHub's event has little more than names. Permissions in this list are those of our app, so the person's come below.
        there = [{**each, **known.get(each.get("id"), {}), "installationId": str(installation_id), "permissions": {"push": True}} for each in repositories]
        found = _theirs(config, [each for each in there if not each.get("archived")])
        return found if len(found) == 1 and access.may_change(key, found[0]["full_name"], login) else []
    except (access.NoAccess, access.Unavailable) as why:
        logger.warning("website_owner_said_yes_unread organization=%s why=%s", config.organization_id, why)
        return []


def _possible(repositories: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [each for each in github.push_candidates(repositories) if not each.get("archived")]


def _theirs(config, possible: List[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """The one they have already, the only one there is, or the ones that belong to their address."""
    if known := choice.linked(config):
        return [each for each in possible if github.same_repository(known, each)]
    return possible if len(possible) == 1 else _surely(config.organization, possible)


def _surely(organization, possible: List[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Files are only read when what GitHub's list says is not enough. When they don't help either, the first word of the
    address does: ``yourname`` is the code of yourname.vercel.app or of yourname.com.au."""
    about: Dict[str, Any] = {"domain": organization.domain or "", "brand": organization.name or ""}

    def tied(reasons: Collection[str], **known: Any) -> List[Mapping[str, Any]]:
        names = {row["fullName"] for row in rank_repositories(possible, **known) if set(reasons) & set(row["reasons"])}
        return [each for each in possible if each["full_name"] in names]

    return (tied(_SURE, **about) or tied(_SURE, **about, hints=host_config_hints(possible, rank_repositories(possible, **about), domain=about["domain"]))
            or github.domain_matches(about["domain"], possible) or tied({"name_matches_brand"}, domain=about["domain"]))
