"""Fresh GitHub choices for the selected startup and one verified identity."""
from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from content_factory.article_placements import leave_behind
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from integrations.services import github_callback_reasons as github
from integrations.services.github_installations import upsert_github_installation
from integrations.services.github_owner_requests import clear_request
from organizations.models import Organization

from . import access, authority, connecting, ending, inventory, likely, older, trips
from .connecting import CantConnect
from .shown import button

logger = logging.getLogger(__name__)

AWAY = "GitHub doesn't answer right now. Try again in a minute."
_SIGN_IN = button("Sign in to GitHub", "sign_in")
_GIVE = button("Give access", "connect")
_ISSUES = {
    "unavailable": AWAY,
    "incomplete": "GitHub could only show part of the list. Check again or narrow the projects in GitHub.",
    "sign_in": "Sign in to GitHub again to see your projects.",
    "restricted": "Your organisation restricts GitHub access. Check your sign-in with its owner.",
    "suspended": "The MLAI app is suspended on this GitHub account. Ask the owner to restore access.",
    "app_permissions": "The MLAI app needs permission to change website files and open changes. Ask the GitHub owner.",
    "read_only": "You can only read some projects. Ask the owner for permission to change the website.",
    "archived": "Archived or disabled projects cannot be connected. Choose an active project.",
    "missing_scope": "Check that the MLAI app has access to the project on GitHub.",
}


def keep(user, found, **signed_in):
    """Store only installations confirmed in the current user's inventory."""
    # The registry is shared across startups. Take the same row locks in the
    # same order for concurrent callbacks, regardless of GitHub's page order.
    for key, account in sorted(found.installations.items()):
        row = upsert_github_installation(user=user, installation_id=key, account_login=account["login"],
                                         account_type=str(account.get("type") or ""), github_user_name=found.login, **signed_in)
        found.grant = (row.pk, row.updated_at)


def _candidate_id(organization, user, company_id, attempt, row, revision):
    """Bind the opaque choice to its viewer, attempt, grant, project and branch."""
    identity = (str(organization.pk), str(user.pk), str(company_id), attempt.get("attemptId"), revision,
                row["githubUserId"], row["installationId"], row["id"], row["full_name"], row.get("default_branch"))
    return salted_hmac("github-candidate-v1", repr(identity), algorithm="sha256").hexdigest()


def _visible(organization, user, company_id, attempt):
    authority.require_manager(organization, user, company_id)
    found = inventory.saved(user, expected_id=attempt.get("githubUserId"), expected_login=attempt.get("login"))
    authority.require_manager(organization, user, company_id)
    # User/installation reads may span several pages. A different account,
    # revoked request or replacement trip can win while the provider replies.
    latest = trips.current(organization, user, company_id)
    if any(latest.get(key) != attempt.get(key) for key in ("attemptId", "phase", "githubUserId", "login")):
        raise CantConnect(trips.STALE)
    from .connection_events import record
    record("inventory", organization=organization.pk, user=user.pk, attempt=attempt.get("attemptId"),
           outcome="complete" if found.complete else "incomplete")
    return found


def read(organization, user, *, github=False, company_id=None) -> Dict[str, Any]:
    """Only eligible names in legacy results. Opt-in adds evidence, completeness and identity."""
    attempt = trips.current(organization, user, company_id)
    found = _visible(organization, user, company_id, attempt)
    if not github and found.outcome == "unavailable":
        raise access.Unavailable(AWAY)
    target = authority.public_url(organization)
    ranked = likely.rank_repositories(found.repositories, domain=target, brand=organization.name or "")
    by_name = {row["full_name"]: row for row in found.repositories}
    message = next((words for problem, words in _ISSUES.items() if problem in found.issues), None)
    words = message or ("Not in the list? Give MLAI access to it on GitHub." if ranked
                        else "We can't see your website's code on GitHub yet. Give MLAI access to it.")
    # A legacy client cannot mark a partial row read-only.
    answer = {"repositories": [row["fullName"] for row in ranked] if found.complete else [],
              "words": words, "button": _GIVE if found.complete else _SIGN_IN}
    if github:
        revision = authority.target_revision(organization)
        items = []
        for item in ranked:
            row = by_name[item["fullName"]]
            reasons = list(item["reasons"])
            if likely.exact_address(row, target):
                reasons.append("homepage_matches_address")
            items.append({"candidateId": _candidate_id(organization, user, company_id, attempt, row, revision),
                          "repositoryId": str(row["id"]), "fullName": row["full_name"], "account": row["account"]["login"],
                          "suggestedAddress": likely.public_address(row.get("homepage")), "branchHint": row.get("default_branch"),
                          "reasons": reasons, "eligible": found.complete, "autoPrepare": False})
        answer["inventory"] = {"complete": found.complete, "observedAt": timezone.now().isoformat(),
                               "items": items, "issues": sorted(found.issues), "login": found.login or None}
    return answer


def refresh(organization, user, attempt_id, company_id=None):
    """Check access without granting, launching, selecting or queuing a job."""
    attempt = trips.require(organization, user, attempt_id, company_id)
    found = _visible(organization, user, company_id, attempt)
    if found.outcome == "unavailable":
        raise CantConnect(AWAY, 503)
    with trips.locked(organization) as (org, records):
        row = trips._check(org, user, trips._find(records, user, company_id), attempt_id, company_id)
        if any(row.get(k) != attempt.get(k) for k in ("phase", "githubUserId", "login", "lastCheckedAt")):
            raise CantConnect(trips.STALE)
        if row["phase"] == "waiting_owner" and not found.repositories:
            row.update(lastCheckedAt=timezone.now().isoformat(), issues=sorted(found.issues))
            return
        trips._finish(row, found.outcome, issues=sorted(found.issues),
                      githubUserId=found.github_id or row.get("githubUserId"), login=found.login or row.get("login"))


def choose(organization, user, name="", *, candidate_id="", attempt_id="", expected_revision="", company_id=None, **options):
    """Re-resolve the exact choice and current rights before invoking the single binding path."""
    attempt = trips.current(organization, user, company_id)
    if candidate_id and ((attempt.get("attemptId") or "") != (attempt_id or "") or not expected_revision):
        raise CantConnect(trips.STALE)
    if attempt.get("phase") in ("cancelled", "expired", "superseded"):
        raise CantConnect(trips.STALE)
    if attempt.get("phase") == "connected":
        attempt_id = ""
    elif attempt_id:
        trips.require(organization, user, attempt_id, company_id)
    expected_revision = expected_revision or authority.target_revision(organization)
    authority.assert_current(organization, expected_revision)
    found = _visible(organization, user, company_id, attempt)
    if not found.complete:
        if found.outcome == "unavailable":
            raise CantConnect(AWAY, 503)
        raise CantConnect(next((words for code, words in _ISSUES.items() if code in found.issues), trips.STALE))
    if candidate_id:
        matches = [row for row in found.repositories
                   if _candidate_id(organization, user, company_id, attempt, row, expected_revision) == candidate_id]
    else:
        matches = [row for row in found.repositories if row["full_name"].casefold() == name.strip().casefold()]
    if len(matches) != 1:
        raise CantConnect("This project is no longer available. Check your choices again.")
    row = matches[0]
    if not attempt_id and attempt.get("phase") in ("choose_project", "waiting_owner", trips.ON_THEIR_WAY):
        attempt_id = attempt["attemptId"]
    config, _ = OrganizationContentConfig.objects.get_or_create(organization=organization)
    try:
        take(config, user, row, row["installationId"], expected_revision=expected_revision, attempt_id=attempt_id,
             company_id=company_id, observed=attempt, grant=found.grant, **options)
    except access.Unavailable:
        raise CantConnect(AWAY, 503) from None
    except access.NoAccess as why:
        raise CantConnect(_ISSUES["app_permissions" if why.missing else "missing_scope"]) from None


def linked(config) -> Optional[WebsiteConnection]:
    """The website that this startup has already."""
    known = config.website_connection
    return None if known is None or known.state == WebsiteConnection.State.DISCONNECTED else known


def take(config, user, repository: Mapping[str, Any], installation_id, *, observed, grant, expected_revision, company_id,
         attempt_id="", folder=None, branch="", address="", note="", callback_context=None, automatic_match="") -> None:
    """One binding path for the picker, a verified callback and owner pickup."""
    from . import authority

    authority.require_manager(config.organization, user, company_id)
    url = authority.public_url(config.organization)
    if not url:
        raise CantConnect("Add your website address before connecting GitHub.", 400)
    options = connecting.validate(folder=folder, branch=branch, address=address, note=note)
    chosen = WebsiteConnection(organization=config.organization, authorized_by=user, site_url=url,
                               repository_id=repository["id"], github_repo=str(repository["full_name"]).strip(),
                               installation_id=str(installation_id))
    identity = {"github_user_id": str(repository.get("githubUserId") or ""), "github_login": str(repository.get("login") or "")}
    if authority.enabled():
        identity["automatic_match"] = automatic_match
    chosen.capabilities = identity
    access.check_write_scope(chosen.installation_id)
    key = access.key_for(chosen, write=False)
    chosen.branch = str(repository.get("default_branch") or "") or access.first_branch(key.token, chosen.github_repo)
    with transaction.atomic():
        org = Organization.objects.select_for_update(no_key=True).get(pk=config.organization_id)
        authority.lock_repository(chosen.repository_id, chosen.github_repo)
        config.refresh_from_db()
        # A founder can add a public project below the host root. Read the
        # latest address under the lock without treating it as proof of access.
        from founder_tools.website_address import public_url, website_revision
        if website_revision(config.organization, config=config):
            chosen.site_url = public_url(config.organization, config=config)
        known = config.website_connection
        if known:
            from .queue import lock
            lock(known.pk)
            known.refresh_from_db()
        authority.require_manager(org, user, company_id)
        if not authority.enabled() and (authority.protected(known) or
                trips.current(org, user, company_id).get("protected")):
            raise CantConnect("Setup is paused. You can return to Website later.")
        if callback_context is not None:
            from community_chat.startups.oauth_context import valid_chat_oauth_context
            if not valid_chat_oauth_context(callback_context, user.pk):
                raise CantConnect(trips.STALE)
        authority.assert_current(org, expected_revision)
        if url != authority.public_url(org):
            raise CantConnect("The website address changed. Check it and try again.")
        if attempt_id:
            trips.require(org, user, attempt_id, company_id=company_id)
        trips.check_visit(org, user, company_id, observed, github_id=identity["github_user_id"], callback_context=callback_context)
        if not inventory.same_grant(user, grant, identity["github_login"], lock=True):
            raise CantConnect(trips.STALE)
        if known and github.same_repository(known, repository):
            if connecting._taken(chosen):
                raise connecting.Taken(connecting.Taken.WORDS)
            changed = (known.installation_id, known.authorized_by_id, known.github_repo) != (
                chosen.installation_id, user.pk, chosen.github_repo)
            changed = changed or identity["github_user_id"] != known.capabilities.get("github_user_id", "")
            known.capabilities = {**known.capabilities, **identity}
            if changed:
                connecting.ensure_idle(known)
                known.generation += 1
            known.repository_id, known.github_repo = chosen.repository_id, chosen.github_repo
            known.installation_id, known.authorized_by = chosen.installation_id, user
            authority.remember(known)
            known.save(update_fields=["repository_id", "github_repo", "installation_id", "authorized_by",
                                      "generation", "capabilities", "updated_at"])
            _is_now(config, known)
            connecting.linked_again(known, user, branch=chosen.branch, changed=changed)
            if options:
                connecting.press(known, user, **options)
        else:
            if known:
                connecting.make_room(known)
                leave_behind(known)
                ending.let_go(known)
            authority.remember(chosen, folder_chosen=folder is not None, address_reviewed=True)
            if folder is not None:
                chosen.app_root = options["folder"]
            if branch:
                chosen.branch = options["branch"]
            if address:
                chosen.site_url = options["address"]
            chosen.save()
            ending.follow(chosen)
            older.forget_setup(config)
            _is_now(config, chosen)
            initial = {"app_folder" if k == "folder" else k: v for k, v in options.items() if k != "address"}
            connecting.begin(chosen, user, **initial)
        from .connection_events import record
        record("bound", organization=org.pk, user=user.pk, attempt=attempt_id, target=authority.target_revision(org))
        if attempt_id:
            trips.ended(org, github.CONNECTED, user=user, company_id=company_id, attempt_id=attempt_id)
        else:
            clear_request(config, user=user, company_id=company_id)


def _is_now(config, connection: WebsiteConnection) -> None:
    """The startup's website is this one, and other code reads the name of its repository there."""
    config.website_connection, config.github_repo, config.github_installation_id = connection, connection.github_repo, connection.installation_id
    config.save(update_fields=["website_connection", "github_repo", "github_installation_id", "updated_at"])
