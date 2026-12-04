"""Member-facing rank and reviewed badge projections."""

from collections import defaultdict
from datetime import date
from urllib.parse import urlsplit

from community_chat.account_profiles import public_profile_devices
from community_chat.models import DeviceBindingStatus

from . import ladder
from .access import community_id, flag
from .badges.catalogue import badge_catalogue  # moved; still imported from here by existing callers
from .badge_counts import COUNT_KIND, COUNT_ORIGIN, PUBLISHED, count_key, public_count
from .credits import one_record_enabled
from .display_level import display_cap
from .models import VolunteerMemberState, VolunteerSourceReceipt
from .policy import roo

BADGE_ORIGIN = "volunteer_badges"
BADGE_KIND = "badge_grant"
BADGE_STATUS = "awarded"
PROFILE_KIND = "profile_publication"
TIER_KIND = "badge_tier"
PROFILE_STATUS = "published"


def profile_contributions_enabled():
    return flag("enabled") and flag("profile_contributions_enabled") and one_record_enabled()


def public_evidence_url(value):
    """Accept only public event references."""
    if not isinstance(value, str) or len(value) > 600 or any(c.isspace() for c in value):
        return None
    try:
        link = urlsplit(value)
        if (link.scheme == "https" and link.netloc in {"luma.com", "lu.ma", "events.humanitix.com"}
                and link.path and not link.query and not link.fragment):
            return value
    except ValueError:
        pass
    return None


PUBLIC_POSITION_KEYS = (
    "policy", "level", "rank", "next_level", "points_to_next_level", "next_rank", "points_to_next_rank", "progress",
)


def public_position(total, *, display_cap=None):
    position = ladder.position(total, display_cap=display_cap)
    if position is None:
        return None
    return {key: position[key] for key in PUBLIC_POSITION_KEYS}


def journey_position(total, *, display_cap=None):
    """Private v6 window for the member's own journey; never a 201-level list.

    The public position plus the member's frame, which stays private unless
    they share it, and the total needed for the next level.
    """
    position = ladder.position(total, display_cap=display_cap)
    if position is None:
        return None
    following = position["next_level"]
    return {
        **{key: position[key] for key in PUBLIC_POSITION_KEYS},
        "frame": position["frame"],
        "next_level_threshold_roo": None if following is None else str(ladder.threshold(following)),
    }


def _award_date(metadata):
    """The member-safe ``awarded_on`` string, or None when absent or malformed."""
    value = metadata.get("awarded_on")
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _visible_to_others(definition, visibility):
    """Private badges and badges the member hid are omitted for other members.

    A private badge the member chose to show (``member_visibility="shown"``)
    is visible to everyone.
    """
    return visibility != "hidden" and (not definition["private"] or visibility == "shown")


def _has_public_reason(reason):
    return isinstance(reason, str) and bool(reason.strip())


def _badge(key, reason, grant, count, *, top_tier=None, own=False):
    definition = badge_catalogue()[key]
    result = dict(id=key, name=definition["name"], track=definition["track"],
                  criterion=definition["criterion"], reason=reason,
                  evidence_url=public_evidence_url(grant.metadata.get("public_url")),
                  awarded_on=_award_date(grant.metadata), next_tier=None)
    result.update(public_count(grant, key, count, top_tier=top_tier))
    if own:
        # ``hidden``: other members cannot see it now (a private badge is hidden
        # until the member shows it), the shape the apps' toggle reads.
        result.update(
            private=bool(definition["private"]),
            hidden=not _visible_to_others(definition, grant.metadata.get("member_visibility")),
        )
    return result


def _top_tiers(scope, user_ids, reveal_start=None):
    """Highest awarded, face-up tier threshold per (user, badge)."""
    from .badges.reveal import is_pending

    top = {}
    for row in VolunteerSourceReceipt.objects.filter(
        community=scope, origin=BADGE_ORIGIN, kind=TIER_KIND, status=BADGE_STATUS, actor_id__in=user_ids,
    ).only("actor_id", "kind", "status", "metadata", "created_at"):
        if reveal_start is not None and is_pending(row, reveal_start):
            continue
        metadata = row.metadata if isinstance(row.metadata, dict) else {}
        key, threshold = metadata.get("badge_id"), metadata.get("threshold")
        if isinstance(key, str) and type(threshold) is int and threshold > top.get((row.actor_id, key), 0):
            top[(row.actor_id, key)] = threshold
    return top


class _Viewer:
    """Who is looking: the member themself and MLAI admins see every badge."""

    def __init__(self, viewer):
        self.viewer = viewer
        self.id = getattr(viewer, "pk", None) if getattr(viewer, "is_authenticated", False) else None
        self._admin = None

    def is_admin(self):
        if self._admin is None:
            from roo.permissions import mlai_admin_role

            self._admin = self.id is not None and mlai_admin_role(self.viewer) is not None
        return self._admin

    def sees(self, uid, definition, grant):
        return (
            uid == self.id
            or _visible_to_others(definition, grant.metadata.get("member_visibility"))
            or self.is_admin()
        )


def _public_badge_prevalence(scope, badge_ids, catalogue, viewer_id):
    if not badge_ids or viewer_id is None:
        return {}
    other_members = (
        public_profile_devices().filter(status=DeviceBindingStatus.VERIFIED, revoked_at__isnull=True)
        .exclude(user_id=viewer_id).order_by().values("user_id").distinct()
    )
    member_count = other_members.count()
    if not member_count:
        return {}

    holders = {badge_id: set() for badge_id in badge_ids}
    grants = VolunteerSourceReceipt.objects.filter(
        community=scope, origin=BADGE_ORIGIN, kind=BADGE_KIND, status=BADGE_STATUS,
        actor_id__in=other_members, metadata__badge_id__in=badge_ids,
    ).values_list("actor_id", "metadata__badge_id", "metadata__public_reason", "metadata__member_visibility")
    for actor_id, badge_id, reason, visibility in grants.iterator():
        if _has_public_reason(reason) and _visible_to_others(catalogue[badge_id], visibility):
            holders[badge_id].add(actor_id)
    return {
        badge_id: len(actors) / member_count
        for badge_id, actors in holders.items()
        if len(actors) <= member_count
    }


def profile_progressions(users, *, viewer=None):
    """Project only member-safe fields from authoritative scoped records.

    Badges show for every holder, published or not; the rank and Roo total
    show only for published, reconciled members. ``viewer`` decides private
    and hidden visibility (the member themself and MLAI admins see them).
    """
    from .services import contribution_total

    if not users or not profile_contributions_enabled():
        return {}
    scope = community_id()
    user_ids = set(users)
    published_ids = set(VolunteerSourceReceipt.objects.filter(
        community=scope, origin=BADGE_ORIGIN, kind=PROFILE_KIND,
        status=PROFILE_STATUS, actor_id__in=user_ids,
    ).values_list("actor_id", flat=True))

    states = {
        state.user_id: state for state in VolunteerMemberState.objects.filter(community=scope, user_id__in=published_ids)
    } if published_ids else {}
    counts = {receipt.source_key: receipt for receipt in VolunteerSourceReceipt.objects.filter(
        community=scope, origin=COUNT_ORIGIN, kind=COUNT_KIND, status=PUBLISHED, actor_id__in=user_ids,
    ).only("source_key", "actor_id", "metadata")}
    from .badges.reveal import enabled as reveal_enabled, is_pending as reveal_pending, reveal_from

    reveal_start = reveal_from() if reveal_enabled() else None
    top_tiers = _top_tiers(scope, user_ids, reveal_start)
    looking = _Viewer(viewer)
    catalogue = badge_catalogue()
    badges = defaultdict(dict)
    for grant in VolunteerSourceReceipt.objects.filter(
        community=scope, origin=BADGE_ORIGIN, kind=BADGE_KIND, status=BADGE_STATUS, actor_id__in=user_ids,
    ).order_by("source_key"):
        if not isinstance(grant.metadata, dict):
            continue
        key = grant.metadata.get("badge_id")
        reason = grant.metadata.get("public_reason")
        if not isinstance(key, str) or key not in catalogue or not _has_public_reason(reason):
            continue
        if not looking.sees(grant.actor_id, catalogue[key], grant):
            continue
        # A face-down badge shows nowhere until the member flips it (their own
        # board lists it as a card); admins looking at someone else still see it.
        if (reveal_start is not None and reveal_pending(grant, reveal_start)
                and (grant.actor_id == looking.id or not looking.is_admin())):
            continue
        badges[grant.actor_id][key] = _badge(
            key, reason, grant, counts.get(count_key(grant.actor_id, key)),
            top_tier=top_tiers.get((grant.actor_id, key)), own=grant.actor_id == looking.id,
        )
    prevalence = _public_badge_prevalence(
        scope, {key for by_member in badges.values() for key in by_member}, catalogue, looking.id,
    )
    for by_member in badges.values():
        for key, badge in by_member.items():
            if key in prevalence:
                badge["public_prevalence"] = prevalence[key]
    result = {}
    for uid in (set(states) & published_ids) | set(badges):
        state = states.get(uid)
        total = contribution_total(users[uid], state) if state is not None else None
        ranked = total is not None
        result[uid] = dict(
            rank=public_position(total, display_cap=display_cap(users[uid], total)) if ranked else None,
            contribution_roo=roo(total) if ranked else None,
            badges=sorted(badges[uid].values(), key=lambda badge: (badge["track"], badge["name"])),
        )
    return result
