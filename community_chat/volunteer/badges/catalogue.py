"""Load, normalise and validate ``badge_catalogue.json``.

The runtime loader is tolerant: it fills missing fields with their defaults and
never raises on a rule problem. A badge whose ``auto`` rule is not registered is
treated as inactive (shown, never granted by the engine) and logged once. Only
malformed JSON raises. The strict checks live in ``validation_errors()``, which
a database-free CI test runs.
"""

import json
import logging
from functools import cache
from pathlib import Path

logger = logging.getLogger(__name__)

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "badge_catalogue.json"

MODES = ("auto", "approval", "confirm", "reviewed")
AUDIENCES = ("everyone", "founder", "volunteer", "mentor")
FIELDS = ("id", "name", "track", "criterion", "mode", "rule", "tiers", "private",
          "reversible", "audience", "unit", "staff_ok", "reveal_band")
# Roo paid the first time a member flips a badge over (badges/reveal.py). Each
# badge names its band; a tiered badge's later tiers step up one band each,
# automatic badges no higher than gold.
REVEAL_BANDS = {"starter": 2, "bronze": 5, "silver": 15, "gold": 40, "legend": 100}
REVEAL_BAND_ORDER = tuple(REVEAL_BANDS)
AUTO_TIER_BAND_CAP = "gold"
DEFAULTS = dict(mode="reviewed", rule=None, tiers=(), private=False, reversible=False,
                audience="everyone", unit=None, reveal_band="bronze")


class CatalogueError(ValueError):
    """The catalogue file is not a list of badge objects with string ids."""


def default_staff_ok(mode):
    """Staff accounts may earn every badge except ``auto`` ones (1.4)."""
    return mode != "auto"


def normalise(entry):
    """Return a copy of one entry with every field present.

    A stray ``tiers: null`` becomes ``[]``; ``staff_ok`` is derived from the
    mode when absent. Values are not validated here.
    """
    result = dict(entry)
    for key, value in DEFAULTS.items():
        result.setdefault(key, list(value) if isinstance(value, tuple) else value)
    if result["tiers"] is None:
        result["tiers"] = []
    result.setdefault("staff_ok", default_staff_ok(result["mode"]))
    return result


def load_entries(path=None):
    """Read the raw JSON list; raise ``CatalogueError`` only when it is malformed."""
    with Path(path or CATALOGUE_PATH).open(encoding="utf-8") as file:
        try:
            data = json.load(file)
        except json.JSONDecodeError as error:
            raise CatalogueError(f"badge_catalogue.json is not valid JSON: {error}") from None
    if not isinstance(data, list) or not all(
        isinstance(row, dict) and isinstance(row.get("id"), str) for row in data
    ):
        raise CatalogueError("badge_catalogue.json must be a list of objects with string ids")
    return data


def registry():
    """The registered rules, keyed by rule id."""
    from .rules import REGISTRY

    return REGISTRY


@cache
def badge_catalogue():
    """Every badge, keyed by id, with all fields filled in."""
    catalogue = {row["id"]: normalise(row) for row in load_entries()}
    rules = registry()
    for badge_id, entry in catalogue.items():
        if entry["mode"] == "auto" and entry["rule"] not in rules:
            logger.warning("Badge %s has no registered rule and is inactive", badge_id)
    return catalogue


def definition(badge_id):
    """The catalogue entry, or None for an unknown id."""
    return badge_catalogue().get(badge_id)


def tiers(badge_id):
    """Tier thresholds in ascending order (empty when the badge has none)."""
    entry = definition(badge_id)
    return list(entry["tiers"]) if entry else []


def is_private(badge_id):
    """Whether the badge is hidden from other members by default."""
    entry = definition(badge_id)
    return bool(entry and entry["private"])


def unit(badge_id):
    """The ``[one, many]`` unit noun for count lines, or None."""
    entry = definition(badge_id)
    return entry["unit"] if entry else None


def staff_ok(badge_id):
    """Whether ``is_staff`` accounts may earn the badge."""
    entry = definition(badge_id)
    return bool(entry and entry["staff_ok"])


def is_inactive(badge_id):
    """An ``auto`` badge whose rule is not registered: shown, never granted by the engine."""
    entry = definition(badge_id)
    return bool(entry and entry["mode"] == "auto" and entry["rule"] not in registry())


def next_tier(badge_id, threshold):
    """The first catalogue threshold above ``threshold``, or None."""
    return next((value for value in tiers(badge_id) if threshold is None or value > threshold), None)


def reveal_roo(badge_id, level=None):
    """Whole Roo paid on the first reveal of a badge, or of tier ``level`` (1-based).

    Tier 1 pays the badge's own band; each later tier steps up one band,
    capped at gold for automatic badges and at legend otherwise. Unknown
    badges and unknown bands pay 0.
    """
    entry = definition(badge_id)
    if entry is None or entry["reveal_band"] not in REVEAL_BANDS:
        return 0
    start = REVEAL_BAND_ORDER.index(entry["reveal_band"])
    cap = REVEAL_BAND_ORDER.index(AUTO_TIER_BAND_CAP) if entry["mode"] == "auto" else len(REVEAL_BAND_ORDER) - 1
    step = max(0, (level or 1) - 1)
    return REVEAL_BANDS[REVEAL_BAND_ORDER[max(start, min(start + step, cap))]]


def tier_level(badge_id, threshold):
    """1-based position of ``threshold`` in the badge's tiers, or None."""
    values = tiers(badge_id)
    return values.index(threshold) + 1 if threshold in values else None


def _is_int(value):
    return type(value) is int


def validation_errors(entries=None, *, rules=None, tracks=None):
    """Strict checks for CI. Returns a list of problems (empty when valid).

    Checks: unique ids; every ``track`` is a key of ``BADGE_TRACKS``; ``mode``,
    ``audience``, ``tiers``, ``unit`` and the booleans are well formed; every
    ``auto`` badge's rule is registered and every other badge's rule is null;
    every registered rule's ``badge_ids`` exist and, unless the rule is
    backfill-only, are ``auto`` badges using that rule.
    """
    if entries is None:
        entries = load_entries()
    if rules is None:
        rules = registry()
    if tracks is None:
        from community_chat.admin_member_progress_data import BADGE_TRACKS

        tracks = BADGE_TRACKS
    errors = []
    seen = set()
    by_id = {}
    for raw in entries:
        badge_id = raw.get("id")
        if badge_id in seen:
            errors.append(f"{badge_id}: duplicate id")
        seen.add(badge_id)
        unknown = set(raw) - set(FIELDS)
        if unknown:
            errors.append(f"{badge_id}: unknown fields {sorted(unknown)}")
        for key in ("name", "track", "criterion"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                errors.append(f"{badge_id}: {key} must be a non-empty string")
        entry = normalise(raw)
        by_id[badge_id] = entry
        if entry["track"] not in tracks:
            errors.append(f"{badge_id}: track {entry['track']!r} is not mapped in BADGE_TRACKS")
        if entry["mode"] not in MODES:
            errors.append(f"{badge_id}: mode {entry['mode']!r} is not one of {MODES}")
        if entry["audience"] not in AUDIENCES:
            errors.append(f"{badge_id}: audience {entry['audience']!r} is not one of {AUDIENCES}")
        if "reveal_band" not in raw or raw["reveal_band"] not in REVEAL_BANDS:
            errors.append(f"{badge_id}: reveal_band must be one of {list(REVEAL_BANDS)}")
        for key in ("private", "reversible", "staff_ok"):
            if type(entry[key]) is not bool:
                errors.append(f"{badge_id}: {key} must be a bool")
        values = entry["tiers"]
        if (not isinstance(values, list) or not all(_is_int(value) for value in values)
                or (values and values[0] < 1)
                or any(later <= earlier for earlier, later in zip(values, values[1:]))):
            errors.append(f"{badge_id}: tiers must be strictly ascending ints, the first at least 1")
        noun = entry["unit"]
        if noun is not None and not (
            isinstance(noun, list) and len(noun) == 2 and all(isinstance(word, str) and word for word in noun)
        ):
            errors.append(f"{badge_id}: unit must be [one, many] or null")
        if entry["mode"] == "auto":
            if not isinstance(entry["rule"], str) or entry["rule"] not in rules:
                errors.append(f"{badge_id}: auto badge rule {entry['rule']!r} is not registered")
        elif entry["rule"] is not None:
            errors.append(f"{badge_id}: {entry['mode']} badge must have rule null")
    for rule_id, rule in rules.items():
        if getattr(rule, "id", rule_id) != rule_id:
            errors.append(f"rule {rule_id}: registered under a different id")
        for badge_id in getattr(rule, "badge_ids", ()):
            entry = by_id.get(badge_id)
            if entry is None:
                errors.append(f"rule {rule_id}: badge {badge_id} is not in the catalogue")
            elif not getattr(rule, "backfill_only", False) and (
                entry["mode"] != "auto" or entry["rule"] != rule_id
            ):
                errors.append(f"rule {rule_id}: badge {badge_id} is not an auto badge using this rule")
    return errors
