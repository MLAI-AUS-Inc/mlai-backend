"""Use exact integer amounts from the same packs members can buy."""
from fractions import Fraction


def positive(value):
    return type(value) is int and value > 0


def best_pack(packs):
    """Return only public pricing data. Pack IDs are opaque."""
    eligible = (
        (Fraction(p["amount_cents"], p["points"]), p["amount_cents"], p["points"], key)
        for key, p in packs.items()
        if isinstance(p, dict) and p.get("currency") == "aud"
        and positive(p.get("amount_cents")) and positive(p.get("points"))
    )
    choice = min(eligible, default=None)
    if choice:
        _, cents, points, key = choice
        return {"pack_id": key, "amount_cents": cents, "points": points}
    return None


def unit_points(cents, pack):
    """Round up per unit so cart line totals match the product card."""
    if not positive(cents) or pack is None:
        return None
    price = pack["amount_cents"]
    return (cents * pack["points"] + price - 1) // price
