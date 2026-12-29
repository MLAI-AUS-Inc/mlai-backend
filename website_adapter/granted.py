"""Whether a founder still lets us open their code, as GitHub says it.

They decide that on GitHub, and can take it away and give it back there at any time. Nobody presses anything here. We keep
what we know about their website, and what waited for our access goes on as soon as it is back. GitHub also tells us
when their code has another name, or belongs to another account: it is the same website, and our key to it comes from there.
"""
from __future__ import annotations

from copy import copy
import re
from typing import Any, List, Mapping

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation

from . import access, ending, queue
from .models import WebsiteJob

_CONNECTED, _REVOKED, _DISCONNECTED = (WebsiteConnection.State[name] for name in ("CONNECTED", "REVOKED", "DISCONNECTED"))
_OPEN = (_CONNECTED, WebsiteConnection.State.PAUSED)
_TAKEN_AWAY = frozenset({("installation", "deleted"), ("installation", "suspend"), ("installation_repositories", "removed")})
_GIVEN_BACK = frozenset({("installation", "unsuspend"), ("installation", "new_permissions_accepted"), ("installation_repositories", "added")})
#: What can happen to a repository that stays the same one. GitHub says with each of these what it is called now.
_THE_SAME = frozenset({"renamed", "transferred", "privatized", "publicized", "archived", "unarchived"})
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")


def heard_from_github(event_type: str, payload: Any) -> None:
    """GitHub tells us of everything, and most of it needs no look at anything."""
    said = payload if isinstance(payload, dict) else {}
    action, installation, repository = said.get("action"), said.get("installation"), said.get("repository")
    if event_type == "repository":
        if isinstance(repository, dict) and type(repository.get("id")) is int:
            _heard_of(repository, action)
        return
    if (event_type, action) not in _TAKEN_AWAY | _GIVEN_BACK or not isinstance(installation, dict) or not installation.get("id"):
        return
    access.forget(str(installation["id"]))
    websites = WebsiteConnection.objects.filter(installation_id=str(installation["id"]))
    if event_type == "installation_repositories":
        websites = websites.filter(repository_id__in=_ids(said.get(f"repositories_{action}")))
    if (event_type, action) in _TAKEN_AWAY:
        taken_away(websites)
    else:
        _given_back(websites)


def _ids(repositories: Any) -> List[int]:
    return [each["id"] for each in repositories if isinstance(each, dict) and type(each.get("id")) is int] if isinstance(repositories, list) else []


@transaction.atomic
def taken_away(websites) -> None:
    """We can't open the code of these any more. ``websites`` is a query for them."""
    there, now = list(websites.filter(state__in=_OPEN).values_list("pk", flat=True)), timezone.now()
    WebsiteConnection.objects.filter(pk__in=there, state__in=_OPEN).update(state=_REVOKED, disconnected_at=now, updated_at=now)
    WebsiteConnection.objects.filter(pk__in=there, website_setup__facts__has_key="_directory_v1").update(generation=F("generation") + 1)
    ending.forget_keys(there)


@transaction.atomic
def _given_back(websites) -> None:
    """Who installs our app anew has another installation, and says in MLAI Chat which website it is for."""
    there, now = list(websites.filter(state=_REVOKED, website_setup__isnull=False).values_list("pk", flat=True)), timezone.now()
    WebsiteConnection.objects.filter(pk__in=there, state=_REVOKED).update(state=_CONNECTED, disconnected_at=None, updated_at=now)
    OrganizationContentConfig.objects.filter(website_connection__in=there).update(updated_at=now)
    queue.look_now(WebsiteJob.objects.filter(connection__in=there, problem="reconnect_github"))


def owner_left(organization, user) -> None:
    """Somebody leaves a startup that goes on without them. What they had let us open stays closed, whatever happens at GitHub later.
    Whoever stays connects it again."""
    theirs = WebsiteConnection.objects.filter(organization=organization, authorized_by=user).exclude(state=_DISCONNECTED)
    taken_away(theirs)
    theirs.update(installation_id="", updated_at=timezone.now())


# --- the repository itself -----------------------------------------------------------------------------------------

def _heard_of(repository: Mapping[str, Any], action: Any) -> None:
    websites = WebsiteConnection.objects.filter(repository_id=repository["id"])
    if action == "deleted":
        taken_away(websites)
    elif action in _THE_SAME and _NAME.fullmatch(name := str(repository.get("full_name") or "")):
        now = timezone.now()
        OrganizationContentConfig.objects.filter(website_connection__in=websites).update(github_repo=name, updated_at=now)
        websites.update(github_repo=name, updated_at=now)
        if action == "transferred":
            websites.filter(website_setup__facts__has_key="_directory_v1").update(generation=F("generation") + 1)
            for website in websites.filter(state__in=_OPEN):
                _open_there(website, name.partition("/")[0])


def _open_there(website: WebsiteConnection, account: str) -> None:
    """It belongs to this ``account`` now. The founder may have let us in there as well."""
    known = GitHubInstallation.objects.filter(user=website.authorized_by_id).values_list("installation_id", "account_login") if website.authorized_by_id else ()
    theirs = [installation for installation, _ in sorted(known, key=lambda each: str(each[1]).casefold() != account.casefold())]
    for installation in dict.fromkeys([website.installation_id, *theirs]):
        there = copy(website)
        there.installation_id = installation
        try:
            access.key_for(there, write=False)
        except access.NoAccess:
            continue
        except access.Unavailable:
            return                          # Whoever works on it next finds out.
        now = timezone.now()
        WebsiteConnection.objects.filter(pk=website.pk).update(installation_id=installation, updated_at=now)
        OrganizationContentConfig.objects.filter(website_connection=website).update(github_installation_id=installation, updated_at=now)
        return
    taken_away(WebsiteConnection.objects.filter(pk=website.pk))
