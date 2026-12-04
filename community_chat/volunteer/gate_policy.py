"""Versioned level and badge gate catalogue (v6 ladder only). Pure; no Django.

A gate names what a perk needs. It passes when any one of its options holds,
and an option holds when every part of it holds. The numbers come from the
level-gated perks plan, section 5.

Every row ships unlisted. The pull request that enforces a perk flips that
perk's row to ``listed=True``, so members are never shown a perk that nothing
checks yet.
"""

from dataclasses import dataclass

from . import ladder

VERSION = "mlai-gates-v1"
# A readiness gate (elected office) is information only and never a refusal.
KINDS = ("perk", "readiness")


@dataclass(frozen=True)
class Requirement:
    """Every part must hold. A gate passes when any one of its options holds."""

    min_level: int | None = None
    badges: tuple[str, ...] = ()


@dataclass(frozen=True)
class Gate:
    id: str
    title: str
    unlocks: str
    options: tuple[Requirement, ...]
    kind: str = "perk"
    # Shown on the card only once the perk is enforced somewhere.
    listed: bool = False


CATALOGUE = (
    Gate(
        "coworking.price_6", "Coworking for 6 Roo",
        "Book a coworking day for 6 Roo instead of 8.",
        (Requirement(min_level=4),),
    ),
    Gate(
        "coworking.price_4", "Coworking for 4 Roo",
        "Book a coworking day for 4 Roo.",
        (Requirement(min_level=8),),
    ),
    Gate(
        "rooms.conference", "Conference Room",
        "Book the Conference Room.",
        (Requirement(min_level=6),),
    ),
    Gate("merch.tee", "MLAI tee", "Redeem the MLAI tee.", (Requirement(min_level=3),)),
    Gate("merch.hoodie", "MLAI hoodie", "Redeem the MLAI hoodie.", (Requirement(min_level=15),)),
    Gate(
        "chat.promo_post", "Post in #promo-and-offers",
        "Post offers from MLAI Chat.",
        (Requirement(min_level=3), Requirement(badges=("hello.deliver",))),
    ),
    Gate(
        "committee.readiness", "Ready to stand for committee",
        "We'd love you to stand.",
        (Requirement(min_level=30),),
        kind="readiness",
    ),
)
BY_ID = {gate.id: gate for gate in CATALOGUE}


def validate(catalogue=CATALOGUE, badge_ids=None):
    """Raise ValueError when the catalogue is malformed.

    That is a duplicate id, a level outside 1 to ``ladder.MAX_LEVEL``, an
    unknown kind, a gate with no options, an option with no parts, or (when
    ``badge_ids`` is given) a badge id that is not in it.
    """
    seen = set()
    for gate in catalogue:
        if not isinstance(gate.id, str) or not gate.id or gate.id in seen:
            raise ValueError(f"duplicate_or_empty_gate_id:{gate.id}")
        seen.add(gate.id)
        if gate.kind not in KINDS:
            raise ValueError(f"unknown_gate_kind:{gate.id}")
        if not gate.title or not gate.unlocks:
            raise ValueError(f"missing_gate_copy:{gate.id}")
        if not gate.options:
            raise ValueError(f"gate_without_options:{gate.id}")
        for option in gate.options:
            if option.min_level is None and not option.badges:
                raise ValueError(f"empty_gate_option:{gate.id}")
            if option.min_level is not None and (
                type(option.min_level) is not int
                or not 1 <= option.min_level <= ladder.MAX_LEVEL
            ):
                raise ValueError(f"invalid_gate_level:{gate.id}")
            for badge in option.badges:
                if not isinstance(badge, str) or (
                    badge_ids is not None and badge not in badge_ids
                ):
                    raise ValueError(f"unknown_gate_badge:{gate.id}")
    return True
