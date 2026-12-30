"""Recover a GitHub owner request without treating an installation event as consent.

Legacy login-only records are display hints. New waits live in the scoped
website attempt. An event must match the original immutable identity and
scope, then the founder and GitHub must still allow the same connection.
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

FLAG = "ARTICLES_GITHUB_OWNER_APPROVAL_PICKUP_ENABLED"
KEY = "github_owner_request"
REQUEST_DAYS = 30
#: At most this many recent pending requests are read for one webhook.
MAX_PENDING = 200


def enabled() -> bool:
    """Kill switch for the owner-approval pickup; default on."""
    return bool(getattr(settings, FLAG, True))


def request_facts(flow, code):
    """A login hint or unsigned callback parameter cannot establish a requester or account."""
    if not code or not enabled():
        return {}
    from content_factory.models import OrganizationContentConfig
    from integrations.services.github_connections import exchange
    from website_adapter import inventory

    signed_in = exchange(code)
    identifier, login = inventory.identity(signed_in["user_token"])
    facts = {"githubUserId": identifier, "login": login}
    config = OrganizationContentConfig.objects.filter(organization=flow.organization).first()
    known = config and config.website_connection
    # Only an exact, already authorised reconnection fixes the scope in advance.
    # A new install has no trusted selection in GitHub's setup callback.
    if (known and flow.attempt.get("deliberate") and known.authorized_by_id == flow.user.pk
            and known.state == known.State.REVOKED and known.repository_id and known.installation_id
            and (known.capabilities or {}).get("github_user_id") == identifier):
        facts["pickup"] = {"installation": str(known.installation_id), "repository": known.repository_id,
                           "account": known.github_repo.split("/")[0].casefold()}
    return facts


def record_request(*, organization, user_id, company_id, github_logins=()) -> None:
    """Read-compatible legacy marker for existing reminder callers. Never establishes authority."""
    from django.db import transaction
    from content_factory.models import OrganizationContentConfig
    if not enabled() or organization is None or not getattr(organization, "pk", None):
        return
    OrganizationContentConfig.objects.get_or_create(organization=organization)
    with transaction.atomic():
        config = OrganizationContentConfig.objects.select_for_update().get(organization=organization)
        if KEY in (config.article_system or {}):
            return
        config.article_system = {**(config.article_system or {}), KEY: {
            "user_id": user_id, "company_id": str(company_id), "requested_at": timezone.now().isoformat(),
            "github_logins": [str(login).casefold() for login in github_logins if login]}}
        config.save(update_fields=["article_system", "updated_at"])


def clear_request(config, *, user=None, company_id=None) -> None:
    """Forget a pending request once the startup's website is connected."""
    from django.db import transaction
    if KEY not in (config.article_system or {}):
        return
    with transaction.atomic():
        locked = type(config).objects.select_for_update().get(pk=config.pk)
        system = dict(locked.article_system or {})
        if KEY in system:
            legacy = system[KEY]
            if user and (str(legacy.get("user_id")) != str(user.pk)
                         or company_id and legacy.get("company_id") != str(company_id)):
                return
            system.pop(KEY)
            locked.article_system = system
            locked.save(update_fields=["article_system", "updated_at"])
    config.article_system = locked.article_system


#: The ask while the owner has not approved yet, and the picker fallback (plan E13).
WAIT_ASK = "waiting_github_owner_approval"
PICKER_ASK = "choose_repository"


def owner_link() -> str:
    """The copyable link a founder sends their GitHub organisation owner (plan E13).

    The app's public installation page: the owner opens it signed in to
    GitHub and approves MLAI for the organisation. It carries no MLAI state,
    no founder identity and no token, so forwarding it grants nothing.
    """
    from integrations.services.github_connections import GITHUB_APP_SLUG
    return f"https://github.com/apps/{GITHUB_APP_SLUG}/installations/new"


def _moment(value):
    try:
        parsed = parse_datetime(str(value or ""))
    except ValueError:
        return None
    return parsed if parsed is not None and not timezone.is_naive(parsed) else None


def wait_status(config, now=None, *, user=None, company_id=None):
    """Where a founder's owner request stands, for the journey and reminders (plan E13).

    ``None`` when there is no request, the kill switch is off or the
    startup's website is already connected. Otherwise ``{"ask", "state",
    "since", "user_id"}``: ``state`` is ``waiting`` (inside the window, no
    pickup yet; ``ask`` is :data:`WAIT_ASK`), ``ambiguous`` (the owner
    approved but no single repository matched) or ``expired`` (older than
    :data:`REQUEST_DAYS`); both fallbacks ask :data:`PICKER_ASK`. ``since``
    is when that ask began.
    """
    if config is not None and user is not None:
        from website_adapter import trips
        attempt = trips.current(config.organization, user, company_id)
        if attempt:
            if attempt.get("phase") == "waiting_owner":
                return {"ask": WAIT_ASK, "state": "waiting", "since": _moment(attempt["approval"]["since"]),
                        "user_id": user.pk}
            return None
    if not enabled() or config is None or getattr(config, "website_connection_id", None):
        return None
    request = (getattr(config, "article_system", None) or {}).get(KEY)
    if not isinstance(request, dict) or (user and str(request.get("user_id")) != str(user.pk)) or (
            company_id and request.get("company_id") != str(company_id)):
        return None
    if user is not None:
        from website_adapter import authority
        if not authority.may_manage(config.organization, user, company_id):
            return None
    now = now or timezone.now()
    requested_at = _moment(request.get("requested_at"))
    if requested_at is None or requested_at > now + timedelta(minutes=5):
        return None
    pickup = request.get("pickup") if isinstance(request.get("pickup"), dict) else {}
    picked_at = _moment(pickup.get("at"))
    if pickup.get("state") == "ambiguous" and picked_at is not None:
        return {"ask": PICKER_ASK, "state": "ambiguous", "since": picked_at, "user_id": request.get("user_id")}
    expires_at = requested_at + timedelta(days=REQUEST_DAYS)
    if now >= expires_at:
        return {"ask": PICKER_ASK, "state": "expired", "since": expires_at, "user_id": request.get("user_id")}
    return {"ask": WAIT_ASK, "state": "waiting", "since": requested_at, "user_id": request.get("user_id")}


def _matching(requester, installation, account, now):
    """Bound the search by requester before limiting it. An ambiguous set never binds."""
    from content_factory.models import OrganizationContentConfig
    from website_adapter import trips
    configs = (OrganizationContentConfig.objects
               .filter(**{f"article_system__{trips.PENDING}__has_key": requester},
                       updated_at__gte=now - timedelta(days=REQUEST_DAYS))
               .select_related("organization").order_by("-updated_at")[:MAX_PENDING + 1])
    matches = []
    for index, config in enumerate(configs):
        if index == MAX_PENDING:
            return []
        for row in trips._records(config.article_system, now).values():
            scope = row.get("pickup") or {}
            if (row["phase"] == "waiting_owner" and row.get("githubUserId") == requester
                    and scope.get("installation") == installation and scope.get("account") == account):
                matches.append((config, row))
    return matches


def pick_up(event_type, payload) -> int:
    """A verified delivery can resume one unmodified request. Every other case remains manual."""
    from django.contrib.auth import get_user_model
    from website_adapter import back_from_github, inventory, trips
    from website_adapter.connecting import CantConnect
    from . import github_callback_reasons as reasons

    action = payload.get("action")
    if not enabled() or (event_type, action) not in (("installation", "created"), ("installation_repositories", "added")):
        return 0
    installation, requester = payload.get("installation"), payload.get("requester")
    if not isinstance(installation, dict) or not isinstance(requester, dict):
        return 0
    account = installation.get("account")
    if (not isinstance(account, dict) or not account.get("login") or
            any(type(value) is not int or value <= 0 for value in [requester.get("id"), installation.get("id")])):
        return 0
    key, identifier = str(installation["id"]), str(requester["id"])
    matches = _matching(identifier, key, str(account["login"]).casefold(), timezone.now())
    if len(matches) != 1:
        return 0
    config, row = matches[0]
    user = get_user_model().objects.filter(pk=row["userId"], is_active=True).first()
    if not user:
        return 0
    org, company, attempt_id = config.organization, row["companyId"], row["attemptId"]
    try:
        trips.require(org, user, attempt_id, company)
    except CantConnect:
        return 0
    repos = payload.get("repositories_added" if action == "added" else "repositories")
    moment = _moment(installation.get("updated_at"))
    since = _moment(row["approval"]["since"])
    if not moment or not since or moment < since or moment > timezone.now() + timedelta(minutes=5):
        return 0
    if (not isinstance(repos, list) or len(repos) != 1 or not isinstance(repos[0], dict)
            or type(repos[0].get("id")) is not int or repos[0]["id"] != row["pickup"]["repository"]):
        _manual(org, user, company, attempt_id)
        return 0
    found = inventory.saved(user, expected_id=identifier, expected_login=row["login"])
    if not found.complete or len([r for r in found.repositories if r["installationId"] == key]) != 1:
        _manual(org, user, company, attempt_id)
        return 0
    # Only the transition out of waiting_owner can claim a delivery. Persist a
    # receipt before resuming, so parallel webhooks and replays cannot duplicate it.
    with trips.locked(org) as (fresh, records):
        current = trips._find(records, user, company, attempt_id)
        if current.get("phase") != "waiting_owner" or current.get("pickup") != row["pickup"] or current.get("delivery"):
            return 0
        try:
            trips._check(fresh, user, current, attempt_id, company)
        except CantConnect:
            return 0
        current["delivery"] = trips._digest((attempt_id, key, identifier, moment.isoformat(), repos[0]["id"]))
        current["approval"]["automaticPickup"] = False
        claimed = dict(current)
    reason = back_from_github.came_back(config, user, found, attempt=claimed, installation_id=key)
    if reason != reasons.CONNECTED:
        _manual(org, user, company, attempt_id)
    return int(reason == reasons.CONNECTED)


def _manual(org, user, company, attempt_id):
    from website_adapter import trips
    with trips.locked(org) as (_, records):
        row = trips._find(records, user, company, attempt_id)
        if row.get("phase") == "waiting_owner":
            row.pop("pickup", None)
            row["approval"]["automaticPickup"] = False
