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
    noticed: bool = False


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

    def scan_live(self, *, after: Cursor | None, until: datetime, limit: int):
        """Use the change feed when it differs from the historical evidence order."""
        return self.scan(after=after, until=until, limit=limit)

    def reversals(self, *, holders):
        """Reversals for ``holders`` (``(user_id, badge_id, tier)`` tuples). None by default."""
        return []

    def history_hits(self, *, until, since=None):
        """Hits only the backfill can see (pre-``AUTO_SYNC_FROM`` CRM check-ins). None by default.

        The daily scan pages live sources only; the backfill adds these after
        its scan loop, and its dedupe keeps the earliest hit.
        """
        return []


def keyset_values(query, fields, *, order=("pk",), chunk_size=500):
    """Stream scalar projections in bounded SQL pages, with a unique final order key."""
    names = list(dict.fromkeys([*fields, *order]))
    after = Q()
    while True:
        batch = list(query.filter(after).order_by(*order).values(*names)[:chunk_size])
        yield from batch
        if len(batch) < chunk_size:
            return
        equal = {}
        after = Q()
        for field in order:
            value = batch[-1][field]
            after |= Q(**equal, **{f"{field}__gt": value})
            equal[field] = value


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


# ---------------------------------------------------------------------------
# Declarative sources and the two rule shapes most badges use (wave 2, B10).
#
# A ``Source`` names one qualifying queryset, the field that dates the
# condition (``ts``), the member field (``user``) and, for counts, the unit
# that makes two rows the same (``unit``; the row itself when None). A rule
# with one source keysets on that model's pk, so its cursor pk keeps the pk's
# type. A rule with several sources merges their pages on ``(ts, tag, pk)``
# and stores ``"tag:pk"`` as its cursor pk.
# ---------------------------------------------------------------------------

from datetime import time as _time  # noqa: E402

from django.db import models as _models  # noqa: E402


class Source:
    """One qualifying source of a rule. Subclass or pass the pieces as keyword arguments."""

    def __init__(self, tag, model, query, *, ts, user, unit=None, date_ts=False, owners=None, extra=()):
        self.tag = tag                  # evidence label, "<app>.<model>"
        self._model = model             # callable returning the model class (imports stay lazy)
        self._query = query             # callable returning the qualifying queryset
        self.ts = ts                    # field (or annotation) dating the condition
        self.user = user                # field path holding the member id (or the owner key)
        self.unit = unit                # field path (or annotation) of the counted unit; None = the row
        self.date_ts = date_ts          # ``ts`` is a DateField (the condition is true on that day)
        self.owners = owners            # optional resolver for owner keys (see ``OwnerMap``)
        self.extra = tuple(extra)       # further bounded fields a ``ProgressRule`` reads

    def model(self):
        return self._model()

    def query(self):
        return self._query()

    def moment(self, value):
        """The aware datetime for a ``ts`` value (Melbourne midnight for a date)."""
        if self.date_ts:
            return datetime.combine(value, _time.min, tzinfo=MELBOURNE)
        return value

    def bound(self, moment):
        """The ``ts`` lookup value for a cursor or ``until`` moment."""
        return local_date(moment) if self.date_ts else moment


class OwnerMap:
    """Maps raw owner keys (for example Slack user ids) to member ids and back.

    ``to_users(keys)`` gives ``{key: user_id}`` for keys seen on a page;
    ``for_users(user_ids)`` gives ``{key: user_id}`` for the keys of those
    members. Both are one bounded query.
    """

    def to_users(self, keys):  # pragma: no cover - interface
        raise NotImplementedError

    def for_users(self, user_ids):  # pragma: no cover - interface
        raise NotImplementedError


def _source_rows(source, after, until, limit, *, tagged):
    """One keyset page of ``source`` as normalised rows (``key``, ``ts``, ``user_id``, ``unit``, ``ref``, ``pk``)."""
    query = source.query()
    ts = source.ts
    if after is not None:
        after_at, after_pk = after
        bound = source.bound(after_at)
        if after_pk is None:
            query = query.filter(**{f"{ts}__gte": bound})
        elif tagged:
            tag, _, raw = str(after_pk).partition(":")
            same = Q()
            if source.tag > tag:
                same = Q(**{ts: bound})
            elif source.tag == tag:
                same = Q(**{ts: bound, "pk__gt": source.model()._meta.pk.to_python(raw)})
            query = query.filter(Q(**{f"{ts}__gt": bound}) | same) if same else query.filter(**{f"{ts}__gt": bound})
        else:
            query = query.filter(Q(**{f"{ts}__gt": bound}) | Q(**{ts: bound, "pk__gt": after_pk}))
    query = query.filter(**{f"{ts}__lt": source.bound(until)}).order_by(ts, "pk")
    fields = ["pk", ts, source.user] + ([source.unit] if source.unit and source.unit not in (ts, source.user) else [])
    fields += [name for name in source.extra if name not in fields]
    raw = list(query.values(*fields)[:limit])
    owners = source.owners.to_users({row[source.user] for row in raw}) if source.owners else None
    rows = []
    for row in raw:
        user_id = owners.get(row[source.user]) if owners is not None else row[source.user]
        ref = f"{source.tag}:{row['pk']}"
        rows.append(dict(
            key=ref if tagged else row["pk"], pk=row["pk"], ts=source.moment(row[ts]), user_id=user_id,
            unit=(row[source.unit] if source.unit else ref), ref=ref, source=source,
            **{name: row[name] for name in source.extra},
        ))
    return rows


def _sort_value(row, tagged):
    """Page order: ``(ts, pk)``, or ``(ts, tag, pk)`` across sources.

    The pk keeps its own type inside one tag (so ``9`` sorts before ``10``),
    which is the order ``_source_rows`` filters by when it resumes a cursor.
    """
    return (row["ts"], row["source"].tag, row["pk"]) if tagged else (row["ts"], row["pk"])


class SourceRule(Rule):
    """A rule over one or more ``Source`` objects (``sources()``)."""

    def sources(self):  # pragma: no cover - every rule overrides it
        raise NotImplementedError

    def source_model(self):
        return self.sources()[0].model()

    @property
    def tagged(self):
        return len(self.sources()) > 1

    @property
    def pk_field(self):
        if self.tagged:
            return _models.CharField(max_length=64)
        return self.source_model()._meta.pk

    def page_rows(self, *, after, until, limit):
        """``(rows, cursor, more)`` for one merged page (rows include those with no member)."""
        tagged = self.tagged
        rows = []
        for source in self.sources():
            rows.extend(_source_rows(source, after, until, limit + 1, tagged=tagged))
        rows.sort(key=lambda row: _sort_value(row, tagged))
        more = len(rows) > limit
        rows = rows[:limit]
        cursor = (rows[-1]["ts"], rows[-1]["key"]) if rows else None
        return rows, cursor, more

    def _user_filter(self, source, user_ids):
        """``(lookup, mapping)`` restricting ``source`` to ``user_ids`` (mapping: raw key -> user id)."""
        if source.owners is None:
            return {f"{source.user}__in": sorted(user_ids)}, None
        mapping = source.owners.for_users(user_ids)
        return {f"{source.user}__in": sorted(mapping)}, mapping

    def earliest(self, user_ids, *, before=None):
        """``{user_id: earliest qualifying moment}`` across sources. One bounded query per source."""
        from django.db.models import Min

        result = {}
        if not user_ids:
            return result
        for source in self.sources():
            lookup, mapping = self._user_filter(source, user_ids)
            if mapping == {}:
                continue
            query = source.query().filter(**lookup)
            if before is not None:
                query = query.filter(**{f"{source.ts}__lt": source.bound(before)})
            for raw, first in (query.values(source.user).annotate(first=Min(source.ts)).order_by(source.user)
                               .values_list(source.user, "first")[:max(len(user_ids), len(mapping or ()))]):
                user_id = mapping.get(raw) if mapping is not None else raw
                if user_id is None or first is None:
                    continue
                moment = source.moment(first)
                if user_id not in result or moment < result[user_id]:
                    result[user_id] = moment
        return result

    def ranked_units(self, user_ids, *, top, upto=None):
        """``{user_id: [(first moment, unit), ...]}``: each member's first ``top`` distinct units, in order.

        Per source, one aggregate (``Min(ts)`` per member and unit) ranked with
        a window function and cut to ``top`` per member, so the query is
        bounded whatever the history. Units from several sources are merged
        on their earliest moment (the top ``top`` of the union is always within
        the per-source tops).
        """
        from django.db.models import F, Min, Window
        from django.db.models.functions import RowNumber

        merged = {}
        if not user_ids:
            return {}
        for source in self.sources():
            lookup, mapping = self._user_filter(source, user_ids)
            if mapping == {}:
                continue
            query = source.query().filter(**lookup)
            if upto is not None:
                query = query.filter(**{f"{source.ts}__lte": source.bound(upto)})
            unit = source.unit or "pk"
            ranked = (query.values(source.user, unit).annotate(first=Min(source.ts)).annotate(
                rank=Window(RowNumber(), partition_by=[F(source.user)], order_by=[F("first").asc(), F(unit).asc()]),
            ).filter(rank__lte=top).order_by(source.user, "rank").values_list(source.user, unit, "first"))
            for raw, value, first in ranked[:top * max(len(user_ids), len(mapping or ()))]:
                user_id = mapping.get(raw) if mapping is not None else raw
                if user_id is None:
                    continue
                if not source.unit:
                    value = f"{source.tag}:{value}"
                moment = source.moment(first)
                units = merged.setdefault(user_id, {})
                if value not in units or moment < units[value]:
                    units[value] = moment
        return {user_id: sorted(((at, value) for value, at in units.items()), key=lambda item: (item[0], str(item[1])))[:top]
                for user_id, units in merged.items()}


class FirstRule(SourceRule):
    """A single badge for each member's first qualifying row (across the rule's sources)."""

    badge = ""

    @property
    def badge_ids(self):
        return (self.badge,)

    def hit_for(self, row):
        return Hit(row["user_id"], self.badge, None, row["ts"], row["ref"], reason_for(self.badge),
                   noticed=bool(row.get("observed_start")))

    def scan(self, *, after, until, limit):
        rows, cursor, more = self.page_rows(after=after, until=until, limit=limit)
        return self.hits_for_rows(rows, until), cursor, more

    def hits_for_rows(self, rows, until):
        first_at = {}
        for row in rows:
            if row["user_id"] is not None:
                first_at.setdefault(row["user_id"], row["ts"])
        earliest = self.earliest(set(first_at), before=until)
        hits, seen = [], set()
        for row in rows:
            user_id = row["user_id"]
            if user_id is None or user_id in seen:
                continue
            seen.add(user_id)
            if earliest.get(user_id) is not None and earliest[user_id] < first_at[user_id]:
                continue
            hits.append(self.hit_for(row))
        return hits


class ReversibleFirstRule(FirstRule):
    """A ``FirstRule`` whose badge goes when no qualifying row is left (``still``)."""

    reason_code = "undone"

    def still(self, user_ids):
        """Members among ``user_ids`` who still have a qualifying row (``keep_sources``)."""
        kept = set()
        for source in self.keep_sources():
            lookup, mapping = self._user_filter(source, user_ids)
            if mapping == {}:
                continue
            for raw in source.query().filter(**lookup).values_list(source.user, flat=True).distinct()[:len(user_ids) * 4]:
                user_id = mapping.get(raw) if mapping is not None else raw
                if user_id is not None:
                    kept.add(user_id)
        return kept

    def keep_sources(self):
        """Sources that keep the badge (by default the qualifying ones)."""
        return self.sources()

    def reversals(self, *, holders):
        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        kept = self.still(user_ids)
        return [Reversal(user_id, badge_id, tier, self.reason_code)
                for user_id, badge_id, tier in holders if user_id not in kept]


class CountRule(SourceRule):
    """Badges for counts of distinct units: tiers of one badge, a single badge at N, or both.

    ``targets()`` lists ``(badge_id, threshold, tier)``; ``tier`` is the
    threshold for tier rows and None for a single badge. A hit is emitted only
    when the row that makes the Nth distinct unit is on this page, so a
    crossing is reported once, dated by that row.
    """

    tiered_badge = ""      # its catalogue tiers become tier targets
    single = ()            # ((badge_id, threshold), ...) single badges earned at a count

    @property
    def badge_ids(self):
        ids = [badge_id for badge_id, _ in self.single]
        if self.tiered_badge:
            ids.append(self.tiered_badge)
        return tuple(dict.fromkeys(ids))

    def targets(self):
        from ..catalogue import tiers

        found = [(badge_id, threshold, None) for badge_id, threshold in self.single]
        if self.tiered_badge:
            found += [(self.tiered_badge, value, value) for value in tiers(self.tiered_badge)]
        return found

    def top(self):
        return max((threshold for _, threshold, _ in self.targets()), default=1)

    def counted(self, user_ids, *, upto=None):
        """``{user_id: [(moment, unit), ...]}``, the first ``top()`` units. Rules with caps override it."""
        return self.ranked_units(user_ids, top=self.top(), upto=upto)

    def scan(self, *, after, until, limit):
        rows, cursor, more = self.page_rows(after=after, until=until, limit=limit)
        return self.hits_for_rows(rows, until), cursor, more

    def hits_for_rows(self, rows, until):
        users = {row["user_id"] for row in rows if row["user_id"] is not None}
        if not users:
            return []
        last = max(row["ts"] for row in rows)
        units = self.counted(users, upto=last)
        on_page = {}
        for row in rows:
            if row["user_id"] is not None:
                on_page.setdefault((row["user_id"], row["unit"], row["ts"]), row)
        hits = []
        for user_id in sorted(users):
            ordered = units.get(user_id, [])
            for badge_id, threshold, tier in self.targets():
                if len(ordered) < threshold:
                    continue
                at, unit = ordered[threshold - 1]
                row = on_page.get((user_id, unit, at))
                if row is None:
                    continue
                reason = reason_for(badge_id, tier)
                hits.append(Hit(user_id, badge_id, tier, at, row["ref"], reason,
                                noticed=bool(row.get("observed_start"))))
        return hits

    def recount(self, user_ids):
        return {user_id: len(units) for user_id, units in self.counted(user_ids).items()}


class ReversibleCountRule(CountRule):
    """A ``CountRule`` that revokes tiers (and badges) when the count falls below them."""

    reason_code = "count_fell"

    def reversals(self, *, holders):
        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        counts = self.recount(user_ids)
        needed = {}
        for badge_id, threshold, tier in self.targets():
            needed[(badge_id, tier)] = threshold
            if tier is not None:
                needed.setdefault((badge_id, None), threshold)
                needed[(badge_id, None)] = min(needed[(badge_id, None)], threshold)
        result = []
        for user_id, badge_id, tier in holders:
            threshold = needed.get((badge_id, tier))
            if threshold is not None and counts.get(user_id, 0) < threshold:
                result.append(Reversal(user_id, badge_id, tier, self.reason_code))
        return result


class ProgressRule(SourceRule):
    """Badges whose condition needs each member's ordered history (sums, caps, mixed conditions).

    ``crossings(rows)`` takes one member's qualifying rows in time order and
    returns ``[(index, badge_id, tier), ...]``: the row at ``index`` is the
    one that made the condition true. A hit is emitted when that row is on
    this page. Histories are read in bounded pages per member, with additional
    pages only for members whose first page is full.
    """

    history_cap = 200

    def crossings(self, rows):  # pragma: no cover - every rule overrides it
        raise NotImplementedError

    def history(self, user_ids, *, upto=None):
        """``{user_id: [row, ...]}`` in ``(ts, key)`` order, normalised like page rows.

        Each page reads at most ``history_cap`` rows per member using window
        ranks. Continue full histories, so a threshold crossed late still counts.
        """
        from django.db.models import F, Window
        from django.db.models.functions import RowNumber

        tagged = self.tagged
        result = {}
        if not user_ids:
            return result
        for source in self.sources():
            lookup, mapping = self._user_filter(source, user_ids)
            if mapping == {}:
                continue
            query = source.query().filter(**lookup)
            if upto is not None:
                query = query.filter(**{f"{source.ts}__lte": source.bound(upto)})
            fields = ["pk", source.ts, source.user] + [name for name in (source.unit, *source.extra)
                                                       if name and name not in ("pk", source.ts, source.user)]
            owners = set(mapping if mapping is not None else user_ids)
            seen = 0
            while owners:
                end = seen + self.history_cap
                ranked = query.filter(**{f"{source.user}__in": sorted(owners)}).annotate(history_rank=Window(
                    RowNumber(), partition_by=[F(source.user)], order_by=[F(source.ts).asc(), F("pk").asc()],
                )).filter(history_rank__gt=seen, history_rank__lte=end)
                following = set()
                for row in ranked.order_by(source.user, source.ts, "pk").values(
                    *fields, "history_rank",
                )[:len(owners) * self.history_cap]:
                    raw_owner = row[source.user]
                    user_id = mapping.get(raw_owner) if mapping is not None else raw_owner
                    if user_id is None:
                        continue
                    ref = f"{source.tag}:{row['pk']}"
                    result.setdefault(user_id, []).append(dict(
                        key=ref if tagged else row["pk"], pk=row["pk"], ts=source.moment(row[source.ts]),
                        user_id=user_id, unit=(row[source.unit] if source.unit else ref), ref=ref, source=source,
                        **{name: row[name] for name in source.extra},
                    ))
                    if row["history_rank"] == end:
                        following.add(raw_owner)
                owners, seen = following, end
        for rows in result.values():
            rows.sort(key=lambda row: _sort_value(row, tagged))
        return result

    def scan(self, *, after, until, limit):
        rows, cursor, more = self.page_rows(after=after, until=until, limit=limit)
        on_page = {row["ref"] for row in rows if row["user_id"] is not None}
        users = {row["user_id"] for row in rows if row["user_id"] is not None}
        if not users:
            return [], cursor, more
        histories = self.history(users, upto=max(row["ts"] for row in rows))
        hits = []
        for user_id in sorted(users):
            ordered = histories.get(user_id, [])
            for index, badge_id, tier in self.crossings(ordered):
                row = ordered[index]
                if row["ref"] in on_page:
                    hits.append(Hit(user_id, badge_id, tier, row["ts"], row["ref"], reason_for(badge_id, tier)))
        return hits, cursor, more


class ReversibleProgressRule(ProgressRule):
    """A ``ProgressRule`` that revokes a held badge or tier its member's history no longer earns."""

    reason_code = "count_fell"

    def reversals(self, *, holders):
        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        histories = self.history(user_ids)
        earned = {}
        for user_id in user_ids:
            for _, badge_id, tier in self.crossings(histories.get(user_id, [])):
                earned.setdefault(user_id, set()).update({(badge_id, tier), (badge_id, None)})
        return [Reversal(user_id, badge_id, tier, self.reason_code)
                for user_id, badge_id, tier in holders if (badge_id, tier) not in earned.get(user_id, set())]


def threshold_crossings(values, targets):
    """``[(index, badge_id, tier)]`` where the running total of ``values`` first reaches each target."""
    result, total, pending = [], 0, sorted(targets, key=lambda target: target[1])
    for index, value in enumerate(values):
        total += value
        while pending and total >= pending[0][1]:
            badge_id, _, tier = pending.pop(0)
            result.append((index, badge_id, tier))
    return result


STATE_EPOCH = datetime(2000, 1, 1, tzinfo=MELBOURNE)


class QualifyingStateRule(Rule):
    """A state rule (4.2) over the rows that qualify now, paged in pk order and wrapping.

    ``qualifying()`` is the queryset of rows whose condition holds today (the
    filter runs in SQL, so only qualifying rows are read). ``fields`` are the
    bounded columns ``hit_for(row, noticed)`` needs; it returns a ``Hit`` or
    None. ``noticed`` (just before ``until``) dates hits whose source has no
    date. The cursor is ``(STATE_EPOCH, last pk)`` while more rows remain and
    ``(STATE_EPOCH, None)`` at the end, so the next run starts again from the
    first row. The held check in the engine makes a repeat a no-op.
    """

    kind = "state"
    fields: tuple[str, ...] = ("pk",)

    def qualifying(self):  # pragma: no cover - every rule overrides it
        raise NotImplementedError

    def hit_for(self, row, noticed):  # pragma: no cover - every rule overrides it
        raise NotImplementedError

    def scan(self, *, after, until, limit):
        from datetime import timedelta

        after_pk = after[1] if after is not None else None
        query = self.qualifying().order_by("pk")
        if after_pk is not None:
            query = query.filter(pk__gt=after_pk)
        rows = list(query.values(*self.fields)[:limit + 1])
        more = len(rows) > limit
        rows = rows[:limit]
        cursor = (STATE_EPOCH, rows[-1]["pk"]) if more else (STATE_EPOCH, None)
        noticed = until - timedelta(microseconds=1)
        hits = [hit for hit in (self.hit_for(row, noticed) for row in rows) if hit is not None]
        return hits, cursor, more
