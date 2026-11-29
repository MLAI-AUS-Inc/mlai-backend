"""Admin → Badge proposals: open proposals, decisions, and recent badges (02 §8.5 v1, §10.1).

The daily badge report's "Review" buttons and "and N more" links land on these
screens. Gated by the ``badge_proposals`` Admin section (``admin_access``), so
nothing here answers while ``COMMUNITY_CHAT_BADGES_DAILY_ENABLED`` is off.

People are shown by display name (or "MLAI member") and profile id. Never an
email, a pk or evidence text: a proposal's evidence link goes to the member's
admin view only. Decisions go through ``proposals.decide_proposal``, which
re-checks the approver's role and that they are neither the member nor the
nominator.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, Q, Value, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .volunteer.access import VolunteerError, community_id
from .volunteer.badges import keys
from .volunteer.badges.catalogue import definition
from .volunteer.badges.proposals import decide_proposal, proposal_version
from .volunteer.badges.rules.base import MELBOURNE
from .volunteer.badges.state import start_of_local_day
from .volunteer.models import BadgeDigestRun, VolunteerSourceReceipt

LIST_LIMIT = 50
RECENT_LIMIT = 200
MEMBER_FALLBACK = "MLAI member"
#: ``decide_proposal`` refusals, in the codes the apps already map.
DECISION_ERRORS = {
    "invalid_decision": ("invalid_decision", 400),
    "not_allowed": ("not_allowed", 403),
    "proposal_not_found": ("not_found", 404),
    "stale_proposal": ("version_conflict", 409),
}
OUTCOMES = {"approved": "awarded", "skipped": "skipped"}


class BadgeAdminError(Exception):
    """A refused request, answered as ``{"error": code}`` with ``status``."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


def _frontend(path: str, **query) -> str | None:
    base = str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "").rstrip("/")
    if not base:
        return None
    url = f"{base}/#/{path.lstrip('/')}"
    return f"{url}?{urlencode(query)}" if query else url


def _people(user_ids) -> dict:
    ids = sorted({uid for uid in user_ids if isinstance(uid, int)})
    if not ids:
        return {}
    people = {}
    for row in get_user_model().objects.filter(pk__in=ids).values(
        "pk", "first_name", "last_name", "community_chat_profile_id", "avatar_url",
    ):
        avatar = str(row["avatar_url"] or "")
        people[row["pk"]] = {
            "name": f"{row['first_name']} {row['last_name']}".strip() or MEMBER_FALLBACK,
            "profile_id": str(row["community_chat_profile_id"]),
            "avatar_url": avatar if avatar.startswith("https://") else None,
        }
    return people


def _person(people, user_id) -> dict:
    return people.get(user_id) or {"name": MEMBER_FALLBACK, "profile_id": None, "avatar_url": None}


def _badge(badge_id) -> dict:
    entry = definition(badge_id) or {}
    return {
        "id": badge_id,
        "name": entry.get("name") or badge_id,
        "track": entry.get("track"),
        "private": bool(entry.get("private")),
    }


def _blocked(viewer, actor_id, nominated_by) -> str | None:
    if viewer is not None and viewer.pk == actor_id:
        return "self_approval_forbidden"
    if viewer is not None and nominated_by is not None and viewer.pk == nominated_by:
        return "nominator_cannot_approve"
    return None


def list_proposals(viewer, status: str | None = "proposed", *, focus=None) -> dict:
    """List open proposals, including an open deep-link target on the first page."""

    if status not in (None, "", keys.PROPOSED):
        raise BadgeAdminError("invalid_status")
    query = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND, status=keys.PROPOSED,
    )
    ordering = ["occurred_at", "pk"]
    if focus:
        try:
            focused_id = uuid.UUID(str(focus))
        except (TypeError, ValueError):
            raise BadgeAdminError("invalid_proposal") from None
        ordering.insert(0, Case(When(pk=focused_id, then=Value(0)), default=Value(1)))
    rows = list(query.order_by(*ordering).only(
        "pk", "actor_id", "status", "occurred_at", "updated_at", "metadata",
    )[:LIST_LIMIT])
    people = _people(row.actor_id for row in rows)
    proposals = []
    for row in rows:
        metadata = row.metadata if isinstance(row.metadata, dict) else {}
        badge_id = metadata.get("badge_id")
        if not isinstance(badge_id, str):
            continue
        person = _person(people, row.actor_id)
        nominated_by = metadata.get("nominated_by")
        blocked = _blocked(viewer, row.actor_id, nominated_by)
        proposals.append({
            "id": str(row.pk),
            "status": row.status,
            "member": person,
            "badge": _badge(badge_id),
            "nominator_role": "Committee" if nominated_by is not None else None,
            "evidence_url": (_frontend("admin/member-progress", member=person["profile_id"])
                             if person["profile_id"] else None),
            # Admin-only: a committee nomination shows the nominator's own words.
            "reason": str(metadata.get("nomination_note") or metadata.get("public_reason") or "")[:1000] or None,
            "proposed_at": row.occurred_at.isoformat() if row.occurred_at else None,
            "awarded_on": metadata.get("awarded_on") if isinstance(metadata.get("awarded_on"), str) else None,
            "version": proposal_version(row),
            "can_decide": blocked is None,
            "blocked_reason": blocked,
        })
    return {"proposals": proposals, "total": query.count()}


def decide(viewer, proposal_id, decision, version) -> dict:
    """Approve or skip one proposal. Returns ``{"outcome": "awarded" | "skipped"}``."""

    try:
        proposal_id = uuid.UUID(str(proposal_id))
    except (TypeError, ValueError):
        raise BadgeAdminError("not_found", 404) from None
    if decision not in ("approve", "skip"):
        raise BadgeAdminError("invalid_decision")
    if version is not None and not isinstance(version, str):
        raise BadgeAdminError("invalid_version")
    row = (VolunteerSourceReceipt.objects.filter(
        community=community_id(), pk=proposal_id, origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND,
    ).values("actor_id", "metadata__nominated_by").first())
    if row is None:
        raise BadgeAdminError("not_found", 404)
    blocked = _blocked(viewer, row["actor_id"], row["metadata__nominated_by"])
    if blocked:
        raise BadgeAdminError(blocked, 403)
    try:
        result = decide_proposal(proposal_id, viewer, decision, version_token=version or None)
    except VolunteerError as exc:
        code = exc.code
        mapped = DECISION_ERRORS.get(code)
        if code == "self_decision":
            mapped = ("self_approval_forbidden", 403)
        if mapped is None:
            raise
        raise BadgeAdminError(*mapped) from None
    if result.outcome == "already_decided":
        raise BadgeAdminError("already_decided", 409)
    if result.outcome in ("ineligible", "held_back", "recognition_reversed"):
        raise BadgeAdminError(result.outcome, 409)
    return {"outcome": OUTCOMES[result.outcome]}


def _clean_date(value) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise BadgeAdminError("invalid_date") from None


def _clean_badge(value) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or definition(value) is None:
        raise BadgeAdminError("invalid_badge")
    return value


def _report_window(local_date: date | None):
    """``(start, end, run)``: the report's own window, else that Melbourne day before ``local_date``."""

    runs = BadgeDigestRun.objects.filter(community=community_id(), complete=True)
    run = (runs.filter(local_date=local_date) if local_date else runs.order_by("-local_date")).only(
        "pk", "local_date", "mode", "payload",
    ).first()
    if run is not None and isinstance(run.payload, dict):
        window = run.payload.get("window") or {}
        start, end = parse_datetime(str(window.get("start") or "")), parse_datetime(str(window.get("end") or ""))
        if start and end:
            return start, end, run
    anchor = start_of_local_day(timezone.now())
    if local_date is not None:
        anchor = datetime.combine(local_date, time.min, tzinfo=MELBOURNE)
    return anchor - timedelta(days=1), anchor, run


def recent(date_value=None, badge_value=None) -> dict:
    """Badges in one report's window (the report's "and N more" links), newest first.

    Grants and tier-ups of every source except the backfill, like the report.
    While the report is in shadow it also lists that day's "would have
    awarded" names (``shadow: true``; nothing was written for them).
    """

    local_date = _clean_date(date_value)
    badge_id = _clean_badge(badge_value)
    start, end, run = _report_window(local_date)
    query = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind__in=(keys.GRANT_KIND, keys.TIER_KIND),
        status=keys.AWARDED, occurred_at__gte=start, occurred_at__lt=end,
    ).filter(Q(metadata__source__in=["auto", "approval"]) | ~Q(metadata__has_key="source"))
    if badge_id:
        query = query.filter(metadata__badge_id=badge_id)
    rows = list(query.order_by("-occurred_at", "pk").values(
        "actor_id", "kind", "metadata__badge_id", "metadata__threshold", "metadata__awarded_on",
    )[:RECENT_LIMIT])
    total = query.count()
    shadow_rows = []
    payload = run.payload if run is not None and isinstance(run.payload, dict) else {}
    if payload.get("mode", "shadow") != "live" or not rows:
        sections = payload.get("sections") or {}
        for group in (sections.get("would_have_awarded") or {}).get("groups") or ():
            if badge_id and group.get("badge_id") != badge_id:
                continue
            for member in group.get("members") or ():
                if len(rows) + len(shadow_rows) >= RECENT_LIMIT:
                    break
                shadow_rows.append((member.get("user_id"), group.get("badge_id"), member.get("tier")))
            total += int(group.get("total") or 0)
    people = _people([row["actor_id"] for row in rows] + [row[0] for row in shadow_rows])
    grants = []
    for row in rows:
        badge = row["metadata__badge_id"]
        if not isinstance(badge, str):
            continue
        tier = row["metadata__threshold"] if row["kind"] == keys.TIER_KIND else None
        grants.append({
            "member": _person(people, row["actor_id"]), "badge": _badge(badge),
            "tier": tier if isinstance(tier, int) else None,
            "awarded_on": row["metadata__awarded_on"] if isinstance(row["metadata__awarded_on"], str) else None,
            "shadow": False,
        })
    for user_id, badge, tier in shadow_rows:
        if not isinstance(badge, str):
            continue
        grants.append({
            "member": _person(people, user_id), "badge": _badge(badge),
            "tier": tier if isinstance(tier, int) else None, "awarded_on": None, "shadow": True,
        })
    shown = local_date or (run.local_date if run is not None else None)
    return {
        "date": shown.isoformat() if shown else None,
        "badge": _badge(badge_id) if badge_id else None,
        "grants": grants,
        "total": total,
    }
