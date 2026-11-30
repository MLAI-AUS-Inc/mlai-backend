"""Who receives the daily badge report, and how Roo reaches them in Slack (02 §8.4, §9.2).

::

    owners    = active accounts in BADGE_DIGEST_OWNER_ACCOUNT_IDS
    portfolio = accounts of active PointsAdmin rows with an active Community membership
    opt_ins   = StaffNotificationSubscription(badge_digest, enabled, not muted)
    muted     = StaffNotificationSubscription(badge_digest, muted)
    recipients = (owners | portfolio | opt_ins) - muted,
                 kept only for active accounts whose MLAI admin role is
                 superuser, admin or committee

An explicitly configured account roster replaces the default recipients while
still respecting mutes. Only admins can receive member names, review links and
approval buttons. Other named recipients get a report with aggregate awards. Owners are keyed by account, never by a
Slack ID. The Slack ID is the account's own ``slack_id``, else its active
``PointsAdmin.slack_user_id`` (never the ``account:`` placeholder), and never
an email lookup.

Every function here runs a fixed number of queries, whatever the head count.
"""

import re
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth import get_user_model

DIGEST = "badge_digest"
RECIPIENT_ROLES = frozenset({"superuser", "admin", "committee"})
ADMIN_ROW_ROLES = ("admin", "committee")
COMMUNITY_PORTFOLIO = "community"
SLACK_USER_ID = re.compile(r"^[UW][A-Z0-9]+$")
ACCOUNT_SLACK_PREFIX = "account:"
SOURCES = ("owner", "portfolio", "opt_in", "requested", "report_only")


@dataclass(frozen=True)
class Coverage:
    """One account's standing for the report, before the mute and role filters are applied."""

    user_id: int
    owner: bool = False
    portfolio: bool = False
    opt_in: bool = False
    muted: bool = False
    role: str | None = None
    slack_id: str | None = None

    @property
    def source(self):
        """``owner``, ``portfolio`` or ``opt_in`` (in that order of precedence), else None."""
        if self.owner:
            return "owner"
        if self.portfolio:
            return "portfolio"
        if self.opt_in:
            return "opt_in"
        return None

    @property
    def eligible(self):
        """Whether the account may receive the report at all (an MLAI admin role)."""
        return self.role in RECIPIENT_ROLES

    @property
    def subscribed(self):
        return bool(self.eligible and self.source and not self.muted)


@dataclass(frozen=True)
class Recipient:
    user_id: int
    source: str
    slack_id: str | None
    is_owner: bool


def owner_ids():
    """Account pks named in ``BADGE_DIGEST_OWNER_ACCOUNT_IDS`` (strings in settings)."""
    raw = getattr(settings, "BADGE_DIGEST_OWNER_ACCOUNT_IDS", ()) or ()
    return {int(value) for value in raw if str(value).strip().isdecimal()}


def configured_recipient_ids():
    """Explicit delivery roster, or None when the existing role-based roster applies."""
    raw = getattr(settings, "BADGE_DIGEST_RECIPIENT_ACCOUNT_IDS", "") or ""
    if not raw.strip():
        return None
    return {int(value.strip()) for value in raw.split(",") if value.strip().isdecimal()}


def slack_identity(user_slack_id, row_slack_ids=()):
    """The Slack user ID Roo can DM: the account's own, else a points-admin row's. Never an email."""
    own = str(user_slack_id or "").strip()
    if SLACK_USER_ID.fullmatch(own):
        return own
    for value in row_slack_ids:
        value = str(value or "").strip()
        if not value.startswith(ACCOUNT_SLACK_PREFIX) and SLACK_USER_ID.fullmatch(value):
            return value
    return None


def coverage_for(user_ids):
    """``{user_id: Coverage}`` for the given accounts (inactive or unknown ones are left out). Four queries."""
    from roo.models import CommitteePortfolioMembership, PointsAdmin, StaffNotificationSubscription

    ids = sorted({int(uid) for uid in user_ids if uid is not None})
    if not ids:
        return {}
    users = {
        row["pk"]: row for row in get_user_model().objects.filter(pk__in=ids, is_active=True).values(
            "pk", "is_superuser", "slack_id",
        )
    }
    if not users:
        return {}
    roles, row_slack = {}, {}
    for user_id, role, slack in (PointsAdmin.objects.filter(user_id__in=list(users), is_active=True)
                                 .order_by("user_id", "role", "pk").values_list("user_id", "role", "slack_user_id")):
        row_slack.setdefault(user_id, []).append(slack)
        if role in ADMIN_ROW_ROLES:
            # Same pick as ``mlai_admin_role``: the first by role name ("admin" before "committee").
            roles.setdefault(user_id, role)
    portfolio = set(CommitteePortfolioMembership.objects.filter(
        portfolio=COMMUNITY_PORTFOLIO, ended_at__isnull=True,
        points_admin__is_active=True, points_admin__user_id__in=list(users),
    ).values_list("points_admin__user_id", flat=True))
    subscriptions = {
        row["user_id"]: row for row in StaffNotificationSubscription.objects.filter(
            notification=DIGEST, user_id__in=list(users),
        ).values("user_id", "enabled", "muted_at")
    }
    owners = owner_ids()
    result = {}
    for user_id, user in users.items():
        subscription = subscriptions.get(user_id) or {}
        muted = subscription.get("muted_at") is not None
        result[user_id] = Coverage(
            user_id=user_id,
            owner=user_id in owners,
            portfolio=user_id in portfolio,
            opt_in=bool(subscription.get("enabled")) and not muted,
            muted=muted,
            role="superuser" if user["is_superuser"] else roles.get(user_id),
            slack_id=slack_identity(user["slack_id"], row_slack.get(user_id, ())),
        )
    return result


def candidate_ids():
    """Accounts the report could reach before filtering: owners, the Community portfolio, opt-ins. Three queries."""
    from roo.models import CommitteePortfolioMembership, StaffNotificationSubscription

    ids = set(owner_ids())
    ids.update(CommitteePortfolioMembership.objects.filter(
        portfolio=COMMUNITY_PORTFOLIO, ended_at__isnull=True,
        points_admin__is_active=True, points_admin__user__isnull=False,
    ).values_list("points_admin__user_id", flat=True))
    ids.update(StaffNotificationSubscription.objects.filter(
        notification=DIGEST, enabled=True, muted_at__isnull=True,
    ).values_list("user_id", flat=True))
    return ids


def digest_recipients(user_ids=None):
    """Everyone who receives today's report, each with their ``source`` and Slack ID (or None).

    ``user_ids`` narrows the answer (the delivery runner re-checks one person
    just before sending). Ordered by account pk.
    """
    configured = configured_recipient_ids()
    ids = candidate_ids() if configured is None else configured
    if user_ids is not None:
        ids &= {int(uid) for uid in user_ids}
    recipients = []
    for user_id, coverage in sorted(coverage_for(ids).items()):
        if coverage.muted or (configured is None and not coverage.subscribed):
            continue
        source = coverage.source or "requested"
        if not coverage.eligible:
            source = "report_only"
        recipients.append(Recipient(user_id=user_id, source=source,
                                    slack_id=coverage.slack_id,
                                    is_owner=coverage.owner and coverage.eligible))
    return recipients
