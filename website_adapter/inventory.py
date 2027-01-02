"""GitHub's current user ∩ installation inventory, shared by Website and Security.

Rows are evidence for one verified user, not authority over a startup. Never
substitute an app-wide list when the user grant is unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import logging
import re

from django.db import transaction
from django.utils import timezone

from integrations.services.github_installations import user_github_installations
from . import access

logger = logging.getLogger(__name__)

_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_NAME = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
MAX_REPOSITORIES = 1000


@dataclass
class Inventory:
    """Only eligible rows are returned. Unavailable private names never leave this resolver."""

    github_id: str = ""
    login: str = ""
    repositories: list[dict] = field(default_factory=list)
    installations: dict[str, dict] = field(default_factory=dict)
    issues: set[str] = field(default_factory=set)
    complete: bool = True
    # Ephemeral database version of the credential used for this read.
    grant: tuple | None = field(default=None, repr=False)

    def incomplete(self, issue):
        self.complete = False
        self.issues.add(issue)
        return self

    @property
    def outcome(self):
        """Translate access evidence to the closed callback vocabulary."""
        if not self.complete:
            if "sign_in" in self.issues:
                return "authorization_failed"
            if "unavailable" in self.issues or "incomplete" in self.issues:
                return "unavailable"
            return "repository_access"
        if self.repositories:
            return "multiple_repos"
        return "repository_access" if self.issues else "no_repo"


def identity(token, budget=None):
    """Read the permanent user identifier directly with this person's OAuth grant."""
    user = access._read(access.as_user(token, "user", budget=budget or access.ReadBudget()))
    login, identifier = user.get("login"), user.get("id")
    if (not isinstance(login, str) or not _LOGIN.fullmatch(login)
            or type(identifier) is not int or identifier < 1):
        raise access.Unavailable("Could not verify the GitHub identity")
    return str(identifier), login


def _eligible(repo, *, read_only):
    permissions = repo.get("permissions")
    if not isinstance(permissions, dict):
        return "missing_scope"
    if repo.get("disabled") or repo.get("archived"):
        return "archived"
    if permissions.get("push") is True or permissions.get("admin") is True:
        return ""
    if permissions.get("pull") is True:
        return "" if read_only else "read_only"
    return "missing_scope"


def _app_issue(installation, *, read_only):
    if installation.get("suspended_at"):
        return "suspended"
    permissions = installation.get("permissions")
    if not isinstance(permissions, dict):
        return "app_permissions"
    if read_only:
        return "" if permissions.get("contents") in ("read", "write") else "app_permissions"
    return "" if all(permissions.get(key) == "write" for key in ("contents", "pull_requests")) else "app_permissions"


def resolve(token, *, expected_id="", expected_login="", installation_id="", read_only=False):
    """One bounded pass across accounts, regardless of the callback's installation hint."""
    budget = access.ReadBudget()
    result = Inventory()
    try:
        identifier, login = identity(token, budget)
        if ((expected_id and str(expected_id) != identifier)
                or (expected_login and expected_login.casefold() != login.casefold())):
            return result.incomplete("sign_in")
        result.github_id, result.login = identifier, login
        installations = access.listed(token, "user/installations", "installations", budget=budget)
        if installation_id and str(installation_id) not in {str(row["id"]) for row in installations}:
            return result.incomplete("missing_scope")
        names, ids = set(), set()
        for installation in installations:
            key = str(installation["id"])
            owner = installation.get("account")
            if (not isinstance(owner, dict) or not isinstance(owner.get("login"), str)
                    or not _LOGIN.fullmatch(owner["login"]) or not isinstance(owner.get("type", ""), str)):
                return result.incomplete("incomplete")
            result.installations[key] = owner
            issue = _app_issue(installation, read_only=read_only)
            if issue:
                result.incomplete(issue)
                continue
            try:
                rows = access.listed(token, f"user/installations/{key}/repositories", "repositories", budget=budget)
            except access.NoAccess as denied:
                if denied.reason == "sign_in":
                    raise
                result.incomplete(denied.reason)
                continue
            for row in rows:
                name, branch = row.get("full_name"), row.get("default_branch")
                if (not isinstance(name, str) or not _NAME.fullmatch(name)
                        or name.split("/")[1] in (".", "..")
                        or branch is not None and (not isinstance(branch, str) or len(branch) > 255
                                                   or any(ord(c) < 32 or c.isspace() for c in branch))
                        or name.split("/")[0].casefold() != owner["login"].casefold()
                        or name.casefold() in names or row["id"] in ids):
                    return Inventory().incomplete("incomplete")
                ids.add(row["id"])
                names.add(name.casefold())
                if len(ids) > MAX_REPOSITORIES:
                    return result.incomplete("incomplete")
                issue = _eligible(row, read_only=read_only)
                if issue:
                    result.issues.add(issue)
                    continue
                result.repositories.append({**row, "installationId": key, "account": owner,
                                            "login": login, "githubUserId": identifier})
    except access.NoAccess as denied:
        return Inventory().incomplete(denied.reason)
    except access.Incomplete:
        return result.incomplete("incomplete")
    except access.Unavailable:
        return result.incomplete("unavailable")
    return result


def _ended(row):
    """GitHub ends a sign-in after eight hours. A minute earlier, so that it lasts for what we are about to ask."""
    return bool(row.github_token_expires_at and row.github_token_expires_at <= timezone.now() + timedelta(minutes=1))


def current_grant(user, expected_login):
    """Inspect the locally stored credential without contacting GitHub. One that ended counts for as long as we can renew it:
    ``saved`` does that before it asks GitHub anything, and when GitHub refuses, the person has to sign in again."""
    accounts = sorted(user_github_installations(user), key=lambda row: (row.last_used_at or row.created_at, row.pk), reverse=True)
    row = next((each for each in accounts if each.github_user_token_encrypted and (
        not expected_login or each.github_user_name.casefold() == expected_login.casefold())), None)
    if row is None or not row.github_user_name or _ended(row) and not row.github_refresh_token_encrypted:
        return None
    return row


@transaction.atomic
def renewed(row):
    """The same sign-in, good for another eight hours. None when GitHub wants this person to sign in again.

    A refresh token works once. Whoever comes second waits for the first, and finds the new one. One sign-in may stand in
    several rows, one for each account where our app is. They are locked in the order of ``repositories.keep``."""
    from integrations.models import GitHubInstallation
    from integrations.services.github_connections import SignInEnded, renew

    rows = list(GitHubInstallation.objects.select_for_update().filter(
        user=row.user_id, github_user_name__iexact=row.github_user_name).order_by("installation_id"))
    row = next((each for each in rows if each.pk == row.pk), None)
    if row is None or not _ended(row):
        return row
    spent = row.github_refresh_token_encrypted
    if not spent:
        return None
    try:
        fresh = renew(spent)
    except SignInEnded:
        fresh = None
        logger.info("github_sign_in_ended user=%s", row.user_id)
    except Exception as why:
        raise access.Unavailable("GitHub could not renew this sign-in now") from why
    for each in rows:
        if each.github_refresh_token_encrypted != spent:
            continue
        each.github_refresh_token_encrypted = fresh["refresh_token"] if fresh else None
        if fresh:
            each.github_user_token_encrypted, each.github_token_expires_at = fresh["user_token"], fresh["token_expires_at"]
        each.save(update_fields=["github_refresh_token_encrypted", "github_user_token_encrypted", "github_token_expires_at", "updated_at"])
    return row if fresh else None


def saved(user, *, expected_id="", expected_login="", read_only=False):
    """Pick one saved grant. An expired or unidentified grant cannot unlock another account."""
    row = current_grant(user, expected_login)
    if row is not None and _ended(row):
        try:
            row = renewed(row)
        except access.Unavailable:
            return Inventory().incomplete("unavailable")
    if row is None:
        return Inventory().incomplete("sign_in")
    result = resolve(row.github_user_token_encrypted, expected_id=expected_id,
                     expected_login=row.github_user_name, read_only=read_only)
    result.grant = (row.pk, row.updated_at)
    if result.login and not same_grant(user, result.grant, result.login):
        return Inventory().incomplete("sign_in")
    return result


def same_grant(user, grant, login, *, lock=False):
    """A concurrent sign-in, deletion or expiry invalidates the observed credential."""
    from integrations.models import GitHubInstallation

    if not grant or not login:
        return False
    rows = GitHubInstallation.objects.filter(user=user, pk=grant[0], updated_at=grant[1], github_user_name__iexact=login)
    if lock:
        rows = rows.select_for_update()
    row = rows.only("github_token_expires_at", "github_user_token_encrypted").first()
    return bool(row and row.github_user_token_encrypted and not _ended(row))


def revalidate(connection) -> bool:
    """Refresh the exact person's rights to this immutable target before a write."""
    from . import authority

    capabilities = connection.capabilities or {}
    expected = capabilities.get("github_user_id")
    if not connection.authorized_by_id or not connection.repository_id or not expected:
        return False
    if not authority.may_manage(connection.organization, connection.authorized_by):
        return False
    found = saved(connection.authorized_by, expected_id=expected, expected_login=capabilities.get("github_login", ""))
    if found.outcome == "unavailable":
        raise access.Unavailable("The current GitHub grant could not be confirmed")
    return found.complete and any(row["id"] == connection.repository_id
                                  and row["installationId"] == str(connection.installation_id)
                                  and row["full_name"].casefold() == connection.github_repo.casefold()
                                  for row in found.repositories)
