"""Canonical human for public badge evidence; a verified association has no wallet effects."""

from django.db.models import Q
from django.utils import timezone

from core.models import SlackFounderAccountLink

from .eligibility import ineligible_ids


def badge_member_ids(user_ids, *, staff_ok=False):
    """Map requested account IDs to eligible people using verified Roo–Founder associations.

    Both sides must pass the normal activity policies. A verified Roo-side alias
    can use its legacy placeholder email because the eligible founder is the
    recipient. An inconsistent association, including a chain, supplies no identity.
    """
    requested = {int(uid) for uid in user_ids if uid is not None}
    if not requested:
        return {}
    active_links = SlackFounderAccountLink.objects.filter(
        verified_at__lte=timezone.now()
    )
    pairs = dict(
        active_links.filter(
            Q(slack_user_id__in=requested) | Q(founder_user_id__in=requested)
        ).values_list("slack_user_id", "founder_user_id")
    )
    accounts = requested | pairs.keys() | set(pairs.values())
    blocked = ineligible_ids(
        accounts, staff_ok=staff_ok, verified_placeholder_aliases=pairs.keys()
    )
    if not pairs:
        return {uid: uid for uid in requested if uid not in blocked}
    # The supported linking service prohibits any account from participating on
    # both sides. Fail closed even for inconsistent legacy/manually-created chains.
    unexpected = active_links.filter(
        Q(slack_user_id__in=pairs.values()) | Q(founder_user_id__in=pairs.keys())
    )
    conflicts = {
        uid
        for pair in unexpected.values_list("slack_user_id", "founder_user_id")
        for uid in pair
    }
    rejected = set(blocked) | conflicts
    result = {uid: uid for uid in requested if uid not in rejected}
    for alias, founder in pairs.items():
        if {alias, founder} & rejected:
            result.pop(alias, None)
            result.pop(founder, None)
        else:
            if alias in requested:
                result[alias] = founder
            if founder in requested:
                result[founder] = founder
    return result


def canonical_badge_member(user_ids, *, staff_ok=False):
    """Return one eligible human only if every supplied source account agrees."""
    requested = {int(uid) for uid in user_ids if uid is not None}
    mapping = badge_member_ids(requested, staff_ok=staff_ok)
    recipients = set(mapping.values())
    return (
        recipients.pop()
        if requested and mapping.keys() == requested and len(recipients) == 1
        else None
    )
