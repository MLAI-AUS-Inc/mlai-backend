"""The rule interface every badge rule implements, and the helpers rules share.

A rule reads one kind of source record and reports ``Hit`` rows (a member
reached a badge) for one bounded page at a time. The engine (``daily.py``, and
the backfill in B9) decides whether a hit is written, previewed or dropped.

Contract (enforced by ``test_badge_rules_contract`` and each rule's tests):

- The cursor is the time the condition became true, never ``created_at``
  unless that is the same moment.
- Keyset pagination on ``(ts, pk)`` (``keyset``), with the cursor pk typed by
  the rule's ``pk_field`` so integer and UUID pks compare as their own type.
  A cursor pk of ``None`` means "from the start of that time" (``ts >= c_ts``).
- The cursor moves only past rows actually processed; a raising scan leaves it
  where it was.
- Bounded columns only (``.values()`` with named fields; JSON is read through
  key lookups, never as a whole column), and no per-row queries.
- ``public_reason`` comes from ``reason_for()``, never from member-written text.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

MELBOURNE = ZoneInfo("Australia/Melbourne")
DEFAULT_ROW_CAP = 500

Cursor = tuple[datetime, Any | None]


@dataclass(frozen=True)
class Hit:
    """A member reached a badge (or one of its tiers)."""

    user_id: int
    badge_id: str
    tier: int | None
    became_true_at: datetime
    evidence_ref: str
    public_reason: str
    public_url: str | None = None
    propose: bool = False
    recognition_id: int | None = None   # approval_history only: the recognition the backfill links


@dataclass(frozen=True)
class Reversal:
    """A held badge (or tier) whose condition no longer holds."""

    user_id: int
    badge_id: str
    tier: int | None
    reason_code: str


class Rule:
    """Base class for badge rules. Subclasses set the class attributes and ``scan``.

    ``kind`` is ``event`` (keyset over dated source rows) or ``state`` (a
    bounded wraparound scan of members, dated when first noticed).
    ``reversals`` is only called for rules whose badges are ``reversible``.
    """

    id: str = ""
    version: int = 1
    badge_ids: tuple[str, ...] = ()
    kind: Literal["event", "state"] = "event"
    row_cap: int = DEFAULT_ROW_CAP
    backfill_only: bool = False

    @property
    def pk_field(self):
        """The source model's pk field, used to type the stored cursor pk."""
        return self.source_model()._meta.pk

    def source_model(self):  # pragma: no cover - every rule overrides it
        raise NotImplementedError

    def scan(self, *, after: Cursor | None, until: datetime, limit: int):
        """Return ``(hits, cursor, more)`` for one page of source rows before ``until``."""
        raise NotImplementedError

    def reversals(self, *, holders):
        """Reversals for ``holders`` (``(user_id, badge_id, tier)`` tuples). None by default."""
        return []


def keyset(query, ts_field, after, until):
    """Filter and order ``query`` for one keyset page on ``(ts_field, pk)``.

    ``after`` is ``(ts, pk)`` with ``pk`` already typed, or ``(ts, None)``
    for ``ts >= after_ts``, or None for "from the start". ``until`` is
    exclusive, so a row at exactly ``until`` is picked up by the next day's run.
    """
    if after is not None:
        after_at, after_pk = after
        if after_pk is None:
            query = query.filter(**{f"{ts_field}__gte": after_at})
        else:
            query = query.filter(Q(**{f"{ts_field}__gt": after_at}) | Q(**{ts_field: after_at, "pk__gt": after_pk}))
    return query.filter(**{f"{ts_field}__lt": until}).order_by(ts_field, "pk")


def page(rows, limit, ts_key):
    """``(rows, cursor, more)`` for a page fetched with ``limit + 1`` rows."""
    more = len(rows) > limit
    rows = rows[:limit]
    cursor = (rows[-1][ts_key], rows[-1]["pk"]) if rows else None
    return rows, cursor, more


def local_date(moment):
    """The Melbourne date of an aware datetime."""
    return timezone.localtime(moment, MELBOURNE).date()


def reason_for(badge_id, tier=None):
    """The member-safe public reason: "{name}: {criterion}." plus the count on tier rows."""
    from ..catalogue import definition

    entry = definition(badge_id) or {}
    name = str(entry.get("name") or badge_id).strip()
    criterion = str(entry.get("criterion") or "").strip().rstrip(".")
    reason = f"{name}: {criterion}." if criterion else f"{name}."
    if tier is not None:
        reason = f"{reason} {tier} reached."
    return reason[:280]


def first_rows(rows, user_key, earlier):
    """Keep page rows that are each member's first qualifying row.

    ``earlier`` is the set of members who already have a qualifying row before
    their page row (one bounded query by the caller). Within the page, only the
    first row per member counts.
    """
    seen = set()
    result = []
    for row in rows:
        user_id = row[user_key]
        if user_id is None or user_id in seen or user_id in earlier:
            seen.add(user_id)
            continue
        seen.add(user_id)
        result.append(row)
    return result


def earlier_holders(query, user_field, ts_field, rows, user_key, ts_key):
    """Members among ``rows`` who have a qualifying row strictly before their first page row.

    One query, bounded by the page's members: it reads each member's earliest
    qualifying time and compares it with the time of their first page row.
    Ties on time are resolved by pk through the page order, so a tie never
    hides a member's first row.
    """
    from django.db.models import Min

    first_at = {}
    for row in rows:
        user_id = row[user_key]
        if user_id is not None and user_id not in first_at:
            first_at[user_id] = row[ts_key]
    if not first_at:
        return set()
    earliest = dict(
        query.filter(**{f"{user_field}__in": sorted(first_at)}).values(user_field)
        .annotate(first=Min(ts_field)).order_by(user_field).values_list(user_field, "first")[:len(first_at)]
    )
    return {user_id for user_id, at in first_at.items()
            if earliest.get(user_id) is not None and earliest[user_id] < at}
