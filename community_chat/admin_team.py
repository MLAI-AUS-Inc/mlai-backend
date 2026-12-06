"""Admin → Users and teams: who holds MLAI admin access, and changes to it.

Admin access is ``roo.permissions.mlai_admin_role``: a superuser, or an active
``roo.PointsAdmin`` row linked to the account with role ``admin`` or
``committee``. The same rows carry Roo's points-admin roles in Slack
(``portfolio_lead`` and ``partner`` too) and the committee team ("portfolio").

Rules:

* Any MLAI admin may look. Only a superuser or an ``admin`` may change anyone.
* Superusers are managed in Django and are read-only here.
* Nobody changes their own role or removes themselves, so nobody locks
  themselves out by accident. Changing your own team is fine.
* The last ``admin`` row can't be demoted or removed while no active
  superuser exists.
* Removing someone deactivates their row (never deletes it), which also ends
  their Roo points-admin role and keeps their ledger history.

Teams (02 §9.3): a person may be on several committee portfolios
(``roo.CommitteePortfolioMembership``). ``PointsAdmin.portfolio`` stays the
primary team and is always one of the active memberships, or null; every write
here keeps that true. Memberships are ended, never deleted.

Daily badge report (``digests.badge_digest``): owners and the Community
portfolio get it by default; anyone with an MLAI admin role may opt in or out.
Managers may change anyone's, a committee member only their own, and nobody
but an owner may turn off an owner's.

Every change is written to ``crm.CrmAuditEvent`` as an ``edit`` with
``target_type="admin_team_member"`` (or ``"staff_notification"`` for a report
change of an account with no row, such as a superuser).
"""

from __future__ import annotations

import logging
import uuid

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from roo.models import CommitteePortfolioMembership, PointsAdmin, StaffNotificationSubscription
from roo.permissions import MLAI_ADMIN_ROLES, mlai_admin_role

from .volunteer.badges import recipients as digest_recipients

logger = logging.getLogger(__name__)

AUDIT_TARGET = "admin_team_member"
DIGEST_AUDIT_TARGET = "staff_notification"
BADGE_DIGEST = digest_recipients.DIGEST
DIGESTS = ({"key": BADGE_DIGEST, "label": "Daily badge report"},)
#: Roles that may receive and opt in to staff reports (``mlai_admin_role``).
DIGEST_ROLES = digest_recipients.RECIPIENT_ROLES
#: Roles this screen can grant. Other Roo roles show but are set in Django.
GRANTABLE_ROLES = ("admin", "committee")
ROLE_LABELS = dict(PointsAdmin.ROLE_CHOICES) | {"superuser": "Superuser"}
TEAM_LABELS = dict(PointsAdmin.PORTFOLIO_CHOICES)
ROLE_ORDER = ("superuser", "admin", "committee", "portfolio_lead", "partner")
MANAGER_ROLES = ("superuser", "admin")
SEARCH_MIN = 2
SEARCH_MAX = 100
SEARCH_LIMIT = 10
#: Placeholder Slack ID for an account that has never linked Slack. The
#: column is unique and required; this can never match a real Slack ID.
ACCOUNT_SLACK_PREFIX = "account:"


class TeamError(Exception):
    """A refused change, answered as ``{"error": code}`` with ``status``."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


def can_manage(user) -> bool:
    """Superusers and ``admin`` rows may change the team; committee may look."""

    return mlai_admin_role(user) in MANAGER_ROLES


def _require_manager(actor) -> None:
    if not can_manage(actor):
        raise TeamError("not_allowed", 403)


def _clean_team(team):
    if team in (None, ""):
        return None
    if team not in TEAM_LABELS:
        raise TeamError("invalid_team")
    return team


def _clean_role(role):
    if role not in GRANTABLE_ROLES:
        raise TeamError("invalid_role")
    return role


def _account(user) -> dict:
    return {
        "account_id": str(user.community_chat_profile_id),
        "name": user.full_name or user.email,
        "email": user.email,
        "avatar_url": user.avatar_url or None,
    }


def _teams(row: PointsAdmin | None, memberships) -> list[dict]:
    """Active memberships, primary first; the primary is listed even if its membership is missing."""

    if row is None:
        return []
    found = {}
    for key, is_lead in memberships or ():
        found.setdefault(key, bool(is_lead))
    if row.portfolio and row.portfolio not in found:
        found[row.portfolio] = False
    keys = sorted(found, key=lambda key: (key != row.portfolio, key))
    return [{"key": key, "is_lead": found[key]} for key in keys]


def _digest_state(user, coverage, actor, actor_role) -> dict:
    """The ``digests.badge_digest`` block for one account."""

    is_self = actor is not None and user.pk == getattr(actor, "pk", None)
    manager = actor_role in MANAGER_ROLES
    owner = bool(coverage and coverage.owner)
    can_change = bool(coverage and coverage.eligible) and (manager or (is_self and actor_role in DIGEST_ROLES))
    if owner and not is_self:
        can_change = False
    return {
        "subscribed": bool(coverage and coverage.subscribed),
        "source": coverage.source if coverage else None,
        "muted": bool(coverage and coverage.muted),
        "can_change": can_change,
        "slack_ready": bool(coverage and coverage.slack_id),
    }


def _member(row: PointsAdmin | None, user, actor, context: dict | None = None) -> dict:
    """One person on the screen: a ``PointsAdmin`` row, a superuser, or both.

    ``context`` carries the prefetched ``memberships`` (by row pk), report
    ``coverage`` (by account pk) and the actor's ``actor_role``; without it the
    person shows their primary team only and no report state.
    """

    context = context or {}
    superuser = bool(user and user.is_active and user.is_superuser)
    role = "superuser" if superuser else row.role
    linked = user is not None
    admin_access = bool(
        linked and user.is_active and (superuser or (row is not None and row.role in MLAI_ADMIN_ROLES))
    )
    person = _account(user) if linked else {
        "account_id": None,
        "name": row.slack_user_id,
        "email": None,
        "avatar_url": None,
    }
    is_self = bool(linked and actor is not None and user.pk == actor.pk)
    manageable = row is not None and not superuser
    digests = {}
    if admin_access and "coverage" in context:
        digests[BADGE_DIGEST] = _digest_state(
            user, context["coverage"].get(user.pk), actor, context.get("actor_role"),
        )
    return {
        "id": row.pk if row is not None else None,
        **person,
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        # A superuser's own Roo role, if they also have a row.
        "points_role": row.role if row is not None else None,
        # ``team`` is the primary team, kept for clients that know only one.
        "team": row.portfolio if row is not None else None,
        "primary_team": row.portfolio if row is not None else None,
        "teams": _teams(row, (context.get("memberships") or {}).get(getattr(row, "pk", None))),
        "digests": digests,
        "admin_access": admin_access,
        "linked": linked,
        "is_self": is_self,
        "can_change_role": manageable and not is_self,
        "can_change_team": manageable,
        "can_remove": manageable and not is_self,
        "added_at": row.created_at.isoformat() if row is not None and row.created_at else None,
    }


def _context(rows, users, actor) -> dict:
    """Prefetch memberships (one query) and report coverage (``recipients.coverage_for``) for a screen."""

    row_ids = [row.pk for row in rows if row is not None]
    memberships = {}
    if row_ids:
        for row_id, key, is_lead in (CommitteePortfolioMembership.objects
                                     .filter(points_admin_id__in=row_ids, ended_at__isnull=True)
                                     .order_by("pk").values_list("points_admin_id", "portfolio", "is_lead")):
            memberships.setdefault(row_id, []).append((key, is_lead))
    return {
        "memberships": memberships,
        "coverage": digest_recipients.coverage_for(user.pk for user in users if user is not None),
        "actor_role": mlai_admin_role(actor),
    }


def _one(row, user, actor) -> dict:
    return _member(row, user, actor, _context([row], [user], actor))


def _sort_key(member: dict):
    role = member["role"]
    rank = ROLE_ORDER.index(role) if role in ROLE_ORDER else len(ROLE_ORDER)
    return (not member["admin_access"], rank, (member["name"] or "").lower())


def list_team(actor) -> dict:
    """Everyone with admin access or a Roo team role, plus the choices to offer."""

    User = get_user_model()
    rows = list(PointsAdmin.objects.filter(is_active=True).select_related("user"))
    people = []
    seen_users = set()
    for row in rows:
        user = row.user
        if user is not None:
            if user.pk in seen_users:
                continue
            seen_users.add(user.pk)
        people.append((row, user))
    for user in User.objects.filter(is_superuser=True, is_active=True).exclude(pk__in=seen_users):
        people.append((None, user))
    context = _context([row for row, _ in people], [user for _, user in people], actor)
    members = [_member(row, user, actor, context) for row, user in people]
    members.sort(key=_sort_key)
    return {
        "can_manage": context["actor_role"] in MANAGER_ROLES,
        "members": members,
        "roles": [{"key": key, "label": ROLE_LABELS[key]} for key in GRANTABLE_ROLES],
        "teams": [{"key": key, "label": label} for key, label in PointsAdmin.PORTFOLIO_CHOICES],
        "digests": [dict(item) for item in DIGESTS],
        "admin_count": sum(1 for member in members if member["admin_access"]),
    }


def search_accounts(actor, query: str) -> list[dict]:
    """Up to ten active accounts matching a name or email, to add to the team."""

    _require_manager(actor)
    query = (query or "").strip()
    if len(query) < SEARCH_MIN:
        return []
    query = query[:SEARCH_MAX]
    User = get_user_model()
    users = list(
        User.objects.filter(is_active=True)
        .filter(Q(email__icontains=query) | Q(first_name__icontains=query) | Q(last_name__icontains=query))
        .order_by("first_name", "last_name", "email")[:SEARCH_LIMIT]
    )
    roles = dict(
        PointsAdmin.objects.filter(user__in=users, is_active=True).values_list("user_id", "role")
    )
    results = []
    for user in users:
        current = "superuser" if user.is_superuser else roles.get(user.pk)
        results.append({**_account(user), "role": current, "role_label": ROLE_LABELS.get(current) if current else None})
    return results


def _audit(actor, row: PointsAdmin, change: str, before: dict, after: dict, changes=None) -> None:
    """One audit event per call. ``changes`` names what moved (``role``, ``portfolio_add``, ...)."""

    from crm.models import CrmAuditEvent

    detail = {"change": change, "user_id": row.user_id, "before": before, "after": after}
    if changes:
        detail["changes"] = list(changes)
    CrmAuditEvent.objects.create(
        actor=actor,
        action=CrmAuditEvent.Action.EDIT,
        target_type=AUDIT_TARGET,
        target_id=str(row.pk),
        detail=detail,
    )
    logger.info(
        "admin_team.%s actor=%s row=%s user=%s changes=%s",
        change, getattr(actor, "pk", None), row.pk, row.user_id, ",".join(changes or ()) or change,
    )


def _active_memberships(row: PointsAdmin, *, lock=False) -> list:
    if row.pk is None:
        return []
    query = CommitteePortfolioMembership.objects.filter(points_admin=row, ended_at__isnull=True).order_by("pk")
    if lock:
        query = query.select_for_update()
    return list(query)


def _digest_snapshot(user_id) -> dict:
    coverage = digest_recipients.coverage_for([user_id]).get(user_id) if user_id else None
    return {BADGE_DIGEST: {
        "subscribed": bool(coverage and coverage.subscribed),
        "source": coverage.source if coverage else None,
        "muted": bool(coverage and coverage.muted),
    }}


def _snapshot(row: PointsAdmin) -> dict:
    return {
        "role": row.role, "team": row.portfolio, "is_active": row.is_active,
        "teams": sorted(membership.portfolio for membership in _active_memberships(row)),
        "digests": _digest_snapshot(row.user_id),
    }


def _would_strand_admins(row: PointsAdmin) -> bool:
    """Whether losing this ``admin`` leaves nobody who can manage the team."""

    if row.role != "admin" or not row.is_active:
        return False
    User = get_user_model()
    if User.objects.filter(is_superuser=True, is_active=True).exists():
        return False
    return not (
        PointsAdmin.objects.filter(is_active=True, role="admin", user__is_active=True)
        .exclude(pk=row.pk)
        .exists()
    )


def _actor_slack_id(actor) -> str | None:
    slack_id = getattr(actor, "slack_id", None)
    return str(slack_id)[:50] if slack_id else None


_UNSET = object()


def _clean_teams(teams) -> list[str]:
    """A whole set of teams: known keys, in the order sent, without repeats."""

    if not isinstance(teams, (list, tuple)):
        raise TeamError("invalid_team")
    cleaned = []
    for team in teams:
        key = _clean_team(team) if isinstance(team, str) else None
        if key is None:
            raise TeamError("invalid_team")
        if key not in cleaned:
            cleaned.append(key)
    return cleaned


def _plan_teams(row: PointsAdmin, active: list[str], *, team=_UNSET, teams=_UNSET, primary_team=_UNSET):
    """``(target teams, primary)`` for a change, or None when no team field was sent.

    * ``teams`` replaces the whole set; ``primary_team`` (or ``team``) must be
      one of them; otherwise the current primary stays if kept, else the first.
    * ``team`` alone (clients that know one team) sets the primary and makes
      sure it is a membership. The old primary is ended unless it is the same.
      ``team=None`` clears the primary and ends its membership.
    * ``primary_team`` alone must already be one of the person's teams.
    """

    current = row.portfolio or None
    if teams is not _UNSET:
        target = _clean_teams(teams)
        chosen = primary_team if primary_team is not _UNSET else team
        if chosen is not _UNSET:
            primary = _clean_team(chosen)
            if primary is not None and primary not in target:
                raise TeamError("invalid_team")
        else:
            primary = current if current in target else (target[0] if target else None)
        return target, primary
    if team is not _UNSET:
        primary = _clean_team(team)
        target = [key for key in active if key != current]
        if primary is not None and primary not in target:
            target.append(primary)
        return target, primary
    if primary_team is not _UNSET:
        primary = _clean_team(primary_team)
        if primary is not None and primary not in active:
            raise TeamError("invalid_team")
        return list(active), primary
    return None


def _apply_teams(actor, row: PointsAdmin, memberships: list, plan) -> list[str]:
    """Write a team plan: end removed memberships, add new ones, set the primary. Returns the change names.

    ``row.portfolio`` is changed in memory; the caller saves it.
    """

    if plan is None:
        return []
    target, primary = plan
    changes = []
    now = timezone.now()
    active = {membership.portfolio for membership in memberships}
    for membership in memberships:
        if membership.portfolio not in target:
            membership.ended_at = now
            membership.ended_by = actor if getattr(actor, "pk", None) else None
            membership.save(update_fields=["ended_at", "ended_by"])
            changes.append("portfolio_remove")
    for key in target:
        if key not in active:
            CommitteePortfolioMembership.objects.create(
                points_admin=row, portfolio=key, added_by=actor if getattr(actor, "pk", None) else None,
            )
            changes.append("portfolio_add")
    if (row.portfolio or None) != primary:
        row.portfolio = primary
        changes.append("primary_team")
    return changes


def _plan_changes(row: PointsAdmin, memberships: list, plan) -> bool:
    if plan is None:
        return False
    target, primary = plan
    return set(target) != {m.portfolio for m in memberships} or (row.portfolio or None) != primary


def grant(actor, account_id: str, role: str, team=None, *, teams=_UNSET, primary_team=_UNSET) -> dict:
    """Give an account admin or committee access, reusing any row it has.

    ``team`` (one team) makes sure that team is a membership and the primary;
    ``teams`` sets the whole list. Leaving both out keeps the row's teams.
    """

    _require_manager(actor)
    role = _clean_role(role)
    single = _UNSET if team in (None, "") else _clean_team(team)
    if teams is not _UNSET:
        _clean_teams(teams)
    try:
        profile_id = uuid.UUID(str(account_id))
    except (TypeError, ValueError):
        raise TeamError("not_found", 404) from None
    User = get_user_model()
    user = User.objects.filter(community_chat_profile_id=profile_id, is_active=True).first()
    if user is None:
        raise TeamError("not_found", 404)
    if actor is not None and user.pk == actor.pk:
        raise TeamError("self_change", 409)
    if user.is_superuser:
        raise TeamError("superuser_managed", 409)
    with transaction.atomic():
        row = (
            PointsAdmin.objects.select_for_update()
            .filter(user=user)
            .order_by("-is_active", "-created_at")
            .first()
        )
        if row is None and user.slack_id:
            row = PointsAdmin.objects.select_for_update().filter(slack_user_id=user.slack_id).first()
        if row is None:
            row = PointsAdmin(
                slack_user_id=user.slack_id or f"{ACCOUNT_SLACK_PREFIX}{user.community_chat_profile_id}",
                user=user,
                role=role,
                portfolio=None,
                is_active=True,
                added_by_slack_id=_actor_slack_id(actor),
            )
            plan = _plan_teams(row, [], team=single, teams=teams, primary_team=primary_team)
            if plan is not None:
                row.portfolio = plan[1]
            row.save()
            changes = ["grant", *_apply_teams(actor, row, [], plan)]
            _audit(actor, row, "grant", {}, _snapshot(row), changes)
            return _one(row, user, actor)
        memberships = _active_memberships(row, lock=True)
        plan = _plan_teams(row, [m.portfolio for m in memberships], team=single, teams=teams,
                           primary_team=primary_team)
        if row.is_active and row.role == role and not _plan_changes(row, memberships, plan):
            if row.user_id != user.pk:
                row.user = user
                row.save(update_fields=["user"])
            return _one(row, user, actor)
        before = _snapshot(row)
        if row.is_active and row.role == "admin" and role != "admin" and _would_strand_admins(row):
            raise TeamError("last_admin", 409)
        was_active = row.is_active
        row.user = user
        row.role = role
        row.is_active = True
        changes = ["grant", *_apply_teams(actor, row, memberships, plan)]
        fields = ["user", "role", "is_active", "portfolio"]
        if not was_active:
            row.added_by_slack_id = _actor_slack_id(actor)
            fields.append("added_by_slack_id")
        if (
            user.slack_id
            and row.slack_user_id.startswith(ACCOUNT_SLACK_PREFIX)
            and not PointsAdmin.objects.filter(slack_user_id=user.slack_id).exclude(pk=row.pk).exists()
        ):
            row.slack_user_id = user.slack_id
            fields.append("slack_user_id")
        row.save(update_fields=fields)
        _audit(actor, row, "grant", before, _snapshot(row), changes)
        return _one(row, user, actor)


def _locked_row(row_id, *, active=True, allow_superuser=False) -> PointsAdmin:
    try:
        row_id = int(row_id)
    except (TypeError, ValueError):
        raise TeamError("not_found", 404) from None
    row = PointsAdmin.objects.select_for_update(of=("self",)).select_related("user").filter(pk=row_id, is_active=active).first()
    if row is None:
        raise TeamError("not_found", 404)
    if not allow_superuser and row.user is not None and row.user.is_active and row.user.is_superuser:
        raise TeamError("superuser_managed", 409)
    return row


def _django_admin_bypass(actor, *, from_django_admin: bool) -> bool:
    """Whether a Django admin superuser may act on superuser rows and on their own row.

    MLAI Chat leaves superusers to Django, so Django's admin may change their
    Roo rows. A superuser keeps full access without a row, so ending their own
    row can't lock them out.
    """

    return from_django_admin and bool(getattr(actor, "is_superuser", False))


def update(actor, row_id, *, role=_UNSET, team=_UNSET, teams=_UNSET, primary_team=_UNSET) -> dict:
    """Change someone's role (admin or committee) and/or teams.

    ``teams`` replaces the whole set (with an optional ``primary_team`` from
    it); ``team`` alone sets the primary as older clients expect.
    """

    _require_manager(actor)
    if role is _UNSET and team is _UNSET and teams is _UNSET and primary_team is _UNSET:
        raise TeamError("nothing_to_change")
    if role is not _UNSET:
        role = _clean_role(role)
    if team is not _UNSET:
        team = _clean_team(team)
    if teams is not _UNSET:
        teams = _clean_teams(teams)
    with transaction.atomic():
        row = _locked_row(row_id)
        is_self = actor is not None and row.user_id == actor.pk
        memberships = _active_memberships(row, lock=True)
        plan = _plan_teams(row, [m.portfolio for m in memberships], team=team, teams=teams,
                           primary_team=primary_team)
        role_change = role is not _UNSET and role != row.role
        if not role_change and not _plan_changes(row, memberships, plan):
            return _one(row, row.user, actor)
        before = _snapshot(row)
        changes = []
        if role_change:
            if is_self:
                raise TeamError("self_change", 409)
            if row.role == "admin" and _would_strand_admins(row):
                raise TeamError("last_admin", 409)
            row.role = role
            changes.append("role")
        changes += _apply_teams(actor, row, memberships, plan)
        row.save(update_fields=["role", "portfolio"])
        _audit(actor, row, "update", before, _snapshot(row), changes)
        return _one(row, row.user, actor)


def remove(actor, row_id, *, from_django_admin: bool = False) -> None:
    """Take someone off the team: deactivate their row, keep its history.

    Their team memberships end too (and the primary team is cleared), so a
    later grant starts from no teams unless it names them. A Community
    membership carries member-location access and the daily report, so it
    must never come back by itself.

    ``from_django_admin`` is Django's admin (``roo.PointsAdmin``), which removes
    rows this way instead of deleting them: memberships are protected history.
    """

    _require_manager(actor)
    bypass = _django_admin_bypass(actor, from_django_admin=from_django_admin)
    with transaction.atomic():
        row = _locked_row(row_id, allow_superuser=bypass)
        if not bypass and actor is not None and row.user_id == actor.pk:
            raise TeamError("self_change", 409)
        if _would_strand_admins(row):
            raise TeamError("last_admin", 409)
        before = _snapshot(row)
        memberships = _active_memberships(row, lock=True)
        changes = ["remove", *_apply_teams(actor, row, memberships, ([], None))]
        row.is_active = False
        row.save(update_fields=["is_active", "portfolio"])
        _audit(actor, row, "remove", before, _snapshot(row), changes)


def reactivate(actor, row_id, *, from_django_admin: bool = False) -> None:
    """Turn a removed row back on with its old role and no teams (Django admin only).

    MLAI Chat re-grants through ``grant``; Django's admin also covers the
    Roo-only roles (``portfolio_lead``, ``partner``) that MLAI Chat can't grant.
    Teams are not restored: add them in MLAI Chat's Users and teams.
    """

    _require_manager(actor)
    bypass = _django_admin_bypass(actor, from_django_admin=from_django_admin)
    with transaction.atomic():
        row = _locked_row(row_id, active=False, allow_superuser=bypass)
        if not bypass and actor is not None and row.user_id == actor.pk:
            raise TeamError("self_change", 409)
        if row.user_id and PointsAdmin.objects.filter(is_active=True, user_id=row.user_id).exclude(pk=row.pk).exists():
            raise TeamError("already_active", 409)
        before = _snapshot(row)
        row.is_active = True
        row.added_by_slack_id = _actor_slack_id(actor)
        row.save(update_fields=["is_active", "added_by_slack_id"])
        _audit(actor, row, "grant", before, _snapshot(row), ["grant", "reactivate"])


def set_digest(actor, account_id, notification, subscribed) -> dict:
    """Turn one person's staff report on or off. Returns their member entry.

    Managers may change anyone's; anyone with an MLAI admin role may change
    their own (the committee self-service exception). Nobody but an owner
    turns off, or on, an owner's report (409 ``owner_protected``). Only
    accounts with an MLAI admin role can hold a report (409 ``not_eligible``).

    On: clears a mute, and opts the person in unless they are already covered
    as an owner or by the Community portfolio. Off: mutes it.
    """

    if notification != BADGE_DIGEST:
        raise TeamError("invalid_notification")
    if not isinstance(subscribed, bool):
        raise TeamError("invalid_value")
    try:
        profile_id = uuid.UUID(str(account_id))
    except (TypeError, ValueError):
        raise TeamError("not_found", 404) from None
    actor_role = mlai_admin_role(actor)
    User = get_user_model()
    with transaction.atomic():
        user = User.objects.select_for_update().filter(community_chat_profile_id=profile_id, is_active=True).first()
        if user is None:
            raise TeamError("not_found", 404)
        is_self = actor is not None and user.pk == actor.pk
        if not (actor_role in MANAGER_ROLES or (is_self and actor_role in DIGEST_ROLES)):
            raise TeamError("not_allowed", 403)
        coverage = digest_recipients.coverage_for([user.pk]).get(user.pk)
        if coverage is None or not coverage.eligible:
            raise TeamError("not_eligible", 409)
        if coverage.owner and not is_self:
            raise TeamError("owner_protected", 409)
        row = (PointsAdmin.objects.filter(user=user, is_active=True)
               .order_by("role", "pk").first())
        if coverage.subscribed == subscribed and (subscribed or coverage.muted or not coverage.source):
            return _one(row, user, actor)
        before = _digest_snapshot(user.pk)
        subscription = (StaffNotificationSubscription.objects.select_for_update()
                        .filter(user=user, notification=notification).first())
        if subscription is None:
            subscription = StaffNotificationSubscription(user=user, notification=notification)
        covered = coverage.owner or coverage.portfolio
        if subscribed:
            subscription.muted_at = None
            if not covered:
                subscription.enabled = True
                subscription.source = "opt_in"
            elif not subscription.source:
                subscription.source = coverage.source
        else:
            subscription.muted_at = timezone.now()
            subscription.enabled = False
            subscription.source = subscription.source or coverage.source or "opt_in"
        subscription.updated_by = actor if getattr(actor, "pk", None) else None
        subscription.save()
        change = "digest_subscribe" if subscribed else "digest_unsubscribe"
        after = _digest_snapshot(user.pk)
        if row is not None:
            _audit(actor, row, change, {**_snapshot(row), "digests": before},
                   {**_snapshot(row), "digests": after}, [change])
        else:
            _audit_account(actor, user, change, before, after)
        return _one(row, user, actor)


def _audit_account(actor, user, change: str, before: dict, after: dict) -> None:
    """Audit a report change for an account with no ``PointsAdmin`` row (a superuser)."""

    from crm.models import CrmAuditEvent

    CrmAuditEvent.objects.create(
        actor=actor,
        action=CrmAuditEvent.Action.EDIT,
        target_type=DIGEST_AUDIT_TARGET,
        target_id=str(user.community_chat_profile_id),
        detail={"change": change, "user_id": user.pk, "before": {"digests": before},
                "after": {"digests": after}, "changes": [change]},
    )
    logger.info("admin_team.%s actor=%s user=%s", change, getattr(actor, "pk", None), user.pk)
