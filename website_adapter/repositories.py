"""The repositories that a founder can choose their website from, and what happens when they take one.

An organisation often lets our app see more than each of its people may see. So GitHub is asked as the founder, for as long
as their sign-in there counts, which is eight hours. After that we only know for sure about their own account.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple

from django.db import transaction
from django.utils import timezone

from content_factory.article_placements import leave_behind
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation
from integrations.services import github_callback_reasons as github
from integrations.services.github_installations import upsert_github_installation, user_github_installations
from integrations.services.github_owner_requests import clear_request

from organizations.models import Organization

from . import access, connecting, ending, older, trips
from .connecting import CantConnect
from .likely import rank_repositories
from .shown import Button, button

logger = logging.getLogger(__name__)

AWAY = "GitHub doesn't answer right now. Try again in a minute."
_GIVE, _SIGN_IN = button("Give access", "connect"), button("Sign in to GitHub", "sign_in")
_NOT_LISTED = "Not in the list? Give MLAI access to it on GitHub."
_NONE = "We can't see your website's code on GitHub yet. Give MLAI access to it."
_SIGN_IN_FOR_MORE = "Not in the list? Sign in to GitHub again, and we show you all of them."
_SIGN_IN_FIRST = "GitHub wants you to sign in again before we can show what you have there."
_NOT_SEEN = "We can't see {name} on GitHub. Give MLAI access to it, then choose it again."
_NOT_OPENED = "We can't open {name} on GitHub. Give MLAI access to it, then choose it again."
_NOT_CHANGED = "MLAI may not change the code in {name} yet. Accept the new permissions of the MLAI app on GitHub, then choose it again."


# --- what there is -------------------------------------------------------------------------------------------------

class Seen(NamedTuple):
    """Each repository is as GitHub describes it, with its ``installationId``, its ``account`` and the ``login`` that sees it."""

    repositories: List[Dict[str, Any]]
    all: bool                               # No when GitHub shows the rest only after they signed in again.


def seen(user) -> Seen:
    """Every repository that a founder may change and that our app may open. Raises ``access.Unavailable``."""
    users: Dict[str, List[GitHubInstallation]] = {}         # Some have one GitHub user at work and another at home.
    for each in user_github_installations(user):
        users.setdefault(each.github_user_name, []).append(each)
    found, everything = {}, True
    for login, accounts in users.items():
        rows, whole = _as_them(login, accounts)
        found.update((each["full_name"].casefold(), {**each, "login": login}) for each in rows if each.get("full_name") and not each.get("archived"))
        everything = everything and whole
    return Seen(list(found.values()), everything)


def _as_them(login: str, accounts: List[GitHubInstallation]) -> Tuple[List[Dict[str, Any]], bool]:
    """What one GitHub user can choose from, and whether that is all of it."""
    if token := _newest_token(accounts):
        try:
            return github.push_candidates(shown_to(token)), True
        except access.NoAccess:                     # They took it back on GitHub.
            pass
    own = [each for each in accounts if login and each.account_login.casefold() == login.casefold()]
    return [row for each in own for row in _by_our_app(each)], len(own) == len(accounts)


def shown_to(token: str) -> List[Dict[str, Any]]:
    """What GitHub shows a founder who signed in, in all accounts that have our app."""
    found: List[Dict[str, Any]] = []
    for each in access.listed(token, "user/installations", "installations"):
        try:
            rows = access.listed(token, f"user/installations/{each.get('id')}/repositories", "repositories")
        except access.NoAccess:                     # Our app is suspended in this account.
            continue
        found += _in(rows, each.get("id"), each.get("account") or {})
    return found


def _by_our_app(account: GitHubInstallation) -> List[Dict[str, Any]]:
    """Everything in a founder's own account is theirs, so there our app can answer for them."""
    try:
        rows = access.listed(access.list_key(account.installation_id), "installation/repositories", "repositories")
    except access.NoAccess:                         # It isn't there any more.
        return []
    return _in(rows, account.installation_id, {"login": account.account_login, "type": account.account_type})


def _newest_token(accounts: List[GitHubInstallation]) -> str:
    now = timezone.now()
    until = {each.github_token_expires_at or now + timedelta(days=1): each.github_user_token_encrypted for each in accounts if each.github_user_token_encrypted}
    newest = max(until, default=now)
    return until[newest] if newest > now + timedelta(minutes=1) else ""


def _in(rows: Iterable[Mapping[str, Any]], installation: Any, account: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [{**each, "installationId": str(installation), "account": account} for each in rows]


def keep(user, repositories: Iterable[Mapping[str, Any]], **signed_in: Any) -> None:
    """Remember the accounts that these are in. That is where our key to a repository comes from later."""
    for each in {row["installationId"]: row for row in repositories}.values():
        upsert_github_installation(user=user, installation_id=each["installationId"], account_login=str(each["account"].get("login") or ""),
                                   account_type=str(each["account"].get("type") or ""), **signed_in)


# --- what the screens ask ------------------------------------------------------------------------------------------

def read(organization, user) -> Dict[str, Any]:
    """The list to choose from, with the likeliest first, one sentence for who doesn't find theirs, and what to press then."""
    found = seen(user)
    ranked = rank_repositories(found.repositories, domain=organization.domain or "", brand=organization.name or "")
    words, press = _below(found)
    return {"repositories": [each["fullName"] for each in ranked], "words": words, "button": press}


def _below(found: Seen) -> Tuple[str, Button]:
    if found.all:
        return (_NOT_LISTED if found.repositories else _NONE), _GIVE
    return (_SIGN_IN_FOR_MORE if found.repositories else _SIGN_IN_FIRST), _SIGN_IN


def choose(organization, user, name: str) -> None:
    """The founder says that this repository holds their website. Raises ``CantConnect`` with the words for them."""
    name = name.strip()
    try:
        theirs = next((each for each in seen(user).repositories if each["full_name"].casefold() == name.casefold()), None)
    except access.Unavailable:
        raise CantConnect(AWAY) from None
    if theirs is None:
        raise CantConnect(_NOT_SEEN.format(name=name[:200]))
    keep(user, [theirs], github_user_name=theirs["login"])
    config, _ = OrganizationContentConfig.objects.get_or_create(organization=organization)
    try:
        take(config, user, theirs, theirs["installationId"])
    except access.Unavailable:
        raise CantConnect(AWAY) from None
    except access.NoAccess as why:
        logger.warning("website_not_chosen organization=%s why=%s", organization.pk, why)
        raise CantConnect((_NOT_CHANGED if why.missing else _NOT_OPENED).format(name=theirs["full_name"])) from why


# --- and then ------------------------------------------------------------------------------------------------------

def linked(config) -> Optional[WebsiteConnection]:
    """The website that this startup has already."""
    known = config.website_connection
    return None if known is None or known.state == WebsiteConnection.State.DISCONNECTED else known


def take(config, user, repository: Mapping[str, Any], installation_id) -> None:
    """This repository is their website, so the work on it begins. GitHub said that they may change it, and is asked here
    whether we may. Raises ``CantConnect``, ``access.NoAccess`` or ``access.Unavailable``."""
    chosen = WebsiteConnection(organization=config.organization, authorized_by=user, site_url=config.organization.domain, repository_id=repository["id"],
                               github_repo=str(repository["full_name"]).strip(), installation_id=str(installation_id))
    key = access.key_for(chosen, write=True)
    chosen.branch = str(repository.get("default_branch") or "") or access.first_branch(key.token, chosen.github_repo)       # An event has little more than a name.
    with transaction.atomic():
        Organization.objects.select_for_update(no_key=True).only("pk").get(pk=config.organization_id)
        config.refresh_from_db()
        # A founder can add a public project below the host root. Read the
        # latest address under the lock without treating it as proof of access.
        from founder_tools.website_address import public_url, website_revision
        if website_revision(config.organization, config=config):
            chosen.site_url = public_url(config.organization, config=config)
        known = config.website_connection
        if known and github.same_repository(known, repository):
            known.repository_id, known.github_repo = chosen.repository_id, chosen.github_repo
            known.installation_id, known.authorized_by = chosen.installation_id, user
            known.save(update_fields=["repository_id", "github_repo", "installation_id", "authorized_by", "updated_at"])
            _is_now(config, known)
            connecting.linked_again(known, user, branch=chosen.branch)
        else:
            if known:
                connecting.make_room(known)
                leave_behind(known)
                ending.let_go(known)
            chosen.save()
            ending.follow(chosen)
            older.forget_setup(config)
            _is_now(config, chosen)
            connecting.begin(chosen, user)
    clear_request(config)
    trips.ended(config.organization, github.CONNECTED)


def _is_now(config, connection: WebsiteConnection) -> None:
    """The startup's website is this one, and other code reads the name of its repository there."""
    config.website_connection, config.github_repo, config.github_installation_id = connection, connection.github_repo, connection.installation_id
    config.save(update_fields=["website_connection", "github_repo", "github_installation_id", "updated_at"])
