"""Read-only level and badge gates. v6 ladder only; unknown level never means no.

Nothing here writes to the database or takes a lock: ``contribution_total``
is always given a state that was read without ``state_for``. A member whose
history is still being checked has an unknown level (``None``), and every
caller must treat that as allowed.

A badge counts only when it is an awarded grant receipt under the key
``volunteer-badge:{user}:{badge}``. Proposals, tiers and counts use other
keys and never count, and the profile does not need to be published.
"""

from dataclasses import dataclass

from . import gate_policy, ladder
from .access import VolunteerError, community_id, flag
from .models import VolunteerMemberState, VolunteerSourceReceipt
from .policy import MICROROO, roo
from .profile_progression import BADGE_KIND, BADGE_ORIGIN, BADGE_STATUS, badge_catalogue

ELIGIBLE, LOCKED, UNCONFIRMED = "eligible", "locked", "unconfirmed"
BADGE_KEY_PREFIX = "volunteer-badge:"


class GateError(VolunteerError):
    """A member state that a gate refuses: 403 ``gate_locked``."""

    def __init__(self, gate_id, missing):
        super().__init__("gate_locked", 403)
        self.gate_id, self.missing = gate_id, missing


@dataclass(frozen=True)
class Standing:
    """A member's contribution standing for gates."""

    total: int | None  # microroo; None while the history is unconfirmed
    level: int | None
    badges: frozenset[str]


def contribution_total_readonly(user):
    """The member's contribution total in microroo, or None when unknown.

    Never calls ``state_for``, which locks the member and may create a row.
    """
    if user is None or not flag("enabled"):
        return None
    state = VolunteerMemberState.objects.filter(community=community_id(), user=user).first()
    if state is None:
        return None
    from .services import contribution_total

    return contribution_total(user, state)


def member_level(user):
    """The member's v6 level, or None when it is not known yet."""
    total = contribution_total_readonly(user)
    return None if total is None else ladder.level_for(total)


def badges_for(user):
    """Catalogue badge ids the member holds as awarded grants in this community."""
    if user is None or getattr(user, "pk", None) is None:
        return frozenset()
    prefix = f"{BADGE_KEY_PREFIX}{user.pk}:"
    rows = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=BADGE_ORIGIN, kind=BADGE_KIND,
        status=BADGE_STATUS, actor=user, source_key__startswith=prefix,
    ).values_list("source_key", "metadata__badge_id")
    known = badge_catalogue()
    return frozenset(
        badge for key, badge in rows
        if isinstance(badge, str) and badge in known and key == prefix + badge
    )


def has_badge(user, badge_id):
    """Whether the member holds an awarded grant of ``badge_id``."""
    return badge_id in badges_for(user)


def standing(user):
    """Read the member's total, level and badges without writing anything."""
    total = contribution_total_readonly(user)
    level = None if total is None else ladder.level_for(total)
    return Standing(total, level, badges_for(user))


def _gate(gate):
    if isinstance(gate, gate_policy.Gate):
        return gate
    return gate_policy.BY_ID[gate]


def _level_item(option, current):
    needed = None
    if current.total is not None:
        needed = roo(max(0, ladder.threshold(option.min_level) * MICROROO - current.total))
    return dict(
        type="level", level=option.min_level,
        current_level=current.level, points_needed=needed,
    )


def _badge_item(badge_id):
    definition = badge_catalogue().get(badge_id) or {}
    return dict(type="badge", badge_id=badge_id, name=definition.get("name", badge_id))


def check(user_or_standing, gate):
    """Evaluate one gate for a member or a precomputed ``Standing``.

    Returns ``{"id", "kind", "status", "eligible", "missing"}``. ``eligible``
    is None when unconfirmed, and callers must treat that as allowed.
    ``missing`` holds one list per unmet option, read as "or"; it is empty
    when the gate is eligible. An id that is not in the catalogue raises
    ``KeyError``: that is a programming error, not a member state.
    """
    gate = _gate(gate)
    current = user_or_standing if isinstance(user_or_standing, Standing) else standing(user_or_standing)
    met = unconfirmed = False
    missing = []
    for option in gate.options:
        badges_missing = [badge for badge in option.badges if badge not in current.badges]
        level_ok = option.min_level is None or (
            current.level is not None and current.level >= option.min_level
        )
        if not badges_missing and level_ok:
            met = True
            continue
        if not badges_missing and current.level is None:
            unconfirmed = True
        items = [] if level_ok else [_level_item(option, current)]
        missing.append(items + [_badge_item(badge) for badge in badges_missing])
    if met:
        status, eligible, missing = ELIGIBLE, True, []
    elif unconfirmed:
        status, eligible = UNCONFIRMED, None
    else:
        status, eligible = LOCKED, False
    return dict(id=gate.id, kind=gate.kind, status=status, eligible=eligible, missing=missing)


def allows(result):
    """Unknown is never no: only a known refusal blocks."""
    return result["eligible"] is not False


def require(user, gate_id):
    """Raise ``GateError`` only when the gate is known to be locked.

    A readiness gate is information only and never raises.
    """
    gate = _gate(gate_id)
    result = check(user, gate)
    if gate.kind != "readiness" and not allows(result):
        raise GateError(gate.id, result["missing"])
    return result


def relay_progress(user):
    """Level and badge ids for the trusted chat relay, only when its flag is on."""
    if user is None or not flag("relay_progress_enabled"):
        return {"level": None, "badges": []}
    current = standing(user)
    return {"level": current.level, "badges": sorted(current.badges)}


def unlocks(user):
    """The member's own "what's unlocked" card: their standing and gates."""
    current = standing(user)
    preview = flag("gates_preview_enabled")
    return dict(
        policy=gate_policy.VERSION,
        ladder=ladder.VERSION,
        level=current.level,
        history_reconciled=current.total is not None,
        gates=[
            dict(title=gate.title, unlocks=gate.unlocks, **check(current, gate))
            for gate in gate_policy.CATALOGUE
            if gate.listed or preview
        ],
    )
