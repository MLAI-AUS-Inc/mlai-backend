"""One non-transferable service pass per winning Arcade receipt."""

from collections import Counter

from django.utils import timezone

PRIZES = ("mentorship", "security_scan", "coworking")


def eligible(prize, points):
    """Check the full price after discounts. A free service never uses a pass."""
    if type(points) is not int or points <= 0:
        return False
    return (
        (prize == "mentorship" and points < 100)
        or (prize == "security_scan" and points <= 200)
        or prize == "coworking"
    )


def _wins(user):
    from .arcade import rounds_for
    from .arcade_welcome import PLAYED

    return rounds_for(user).filter(status__in=PLAYED, metadata__prize__in=PRIZES)


def counts(user):
    """Count unused passes independently of the result dismissal queue."""
    prizes = _wins(user).filter(metadata__pass__available=True).values_list("metadata__prize", flat=True)
    return dict(Counter(prizes))


def available(user, prize, points):
    """Preview coverage without reserving or consuming a prize."""
    return eligible(prize, points) and _wins(user).filter(
        metadata__prize=prize, metadata__pass__available=True,
    ).exists()


def _locked_wins(user, prize):
    # Lock in the same order as level claims. Include used passes so concurrent
    # retries see the original reference even if a second pass is available.
    return list(_wins(user).filter(metadata__prize=prize).select_for_update().order_by("pk"))


def redeem(user, prize, points, reference):
    """Use one pass inside the service transaction, once per booking or checkout."""
    if not eligible(prize, points) or not reference:
        return False
    wins = _locked_wins(user, prize)
    for row in wins:
        state = row.metadata["pass"]
        if state.get("reference") == reference:
            return state["points"] == points
        if any(entry["reference"] == reference for entry in state.get("restored", ())):
            return False

    unused = (row for row in wins if row.metadata["pass"]["available"])
    row = min(unused, key=lambda row: row.created_at, default=None)
    if row is None:
        return False
    row.metadata["pass"].update(
        available=False, reference=reference, points=points, used_at=timezone.now().isoformat(),
    )
    row.save(update_fields=("metadata", "updated_at"))
    return True


def restore(user, prize, reference):
    """Undo only the original redemption, never refund wallet points or a later use."""
    if not reference:
        return False
    for row in _locked_wins(user, prize):
        state = row.metadata["pass"]
        if state.get("reference") == reference:
            history = state.get("restored", [])
            history.append({
                "reference": reference, "points": state["points"],
                "used_at": state["used_at"], "restored_at": timezone.now().isoformat(),
            })
            row.metadata["pass"] = {"available": True, "restored": history}
            row.save(update_fields=("metadata", "updated_at"))
            return True
        if any(entry["reference"] == reference for entry in state.get("restored", ())):
            return True
    return False
