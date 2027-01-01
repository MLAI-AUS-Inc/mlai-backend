"""The member's confirmed ceremony level, scoped to its ladder policy."""

from django.utils import timezone

from . import ladder
from .access import community_id
from .models import VolunteerSourceReceipt


def _scope(user):
    return dict(
        actor=user, community=community_id(), origin="volunteer_level",
        kind="confirmed_level", source_key=f"confirmed-level:{ladder.VERSION}:{user.pk}",
    )


def confirmation_rows(user):
    """Private presentation records eligible for erasure with their owner."""
    return VolunteerSourceReceipt.objects.filter(
        actor=user, origin="volunteer_level", kind="confirmed_level",
    )


def baseline(rounds, earned):
    """Preserve the contiguous, unseen, unplayed suffix at cutover."""
    unseen = {
        row.source["level"] for row in rounds
        if row.status == "ready" and row.source["level"] > 0
        and (ceremony := row.metadata.get("level_celebration")) is not None
        and not ceremony.get("seen_at")
    }
    while earned in unseen:
        earned -= 1
    return earned


def level_rounds(user):
    """Return the owned level receipts, including acknowledged plays."""
    from community_chat.arcade import rounds_for

    return rounds_for(user).filter(source__trigger="level").order_by("created_at", "pk")


def confirmed_with_history(receipt, earned, rounds):
    """A reclassified historical award has no ceremony to claim. Advance
    across those levels only, stopping at the next actual crossing.
    """
    confirmed = receipt.metadata["level"]
    if earned <= confirmed:
        return confirmed
    levels = {
        row.source["level"] for row in rounds
        if row.metadata.get("level_celebration") is not None
    }
    while confirmed < earned and confirmed + 1 not in levels:
        confirmed += 1
    return confirmed


def confirmed_level(user, earned, rounds):
    """Read the high-water mark or project the legacy baseline."""
    receipt = VolunteerSourceReceipt.objects.filter(**_scope(user)).first()
    if receipt is None:
        return baseline(rounds, earned)
    return confirmed_with_history(receipt, earned, rounds)


def establish(user, earned, rounds):
    """Store the cutover baseline while the caller holds the member lock."""
    scope = _scope(user)
    receipt = VolunteerSourceReceipt.objects.filter(**scope).first()
    if receipt is not None:
        return receipt
    return VolunteerSourceReceipt.objects.create(
        **scope, metadata={"level": baseline(rounds, earned)},
        occurred_at=timezone.now(), status="recorded",
    )


def display_cap(user, total):
    """Find the maximum visible level without changing contribution progress."""
    if total is None:
        return None
    earned = ladder.level_for(total)
    return confirmed_level(user, earned, level_rounds(user))
