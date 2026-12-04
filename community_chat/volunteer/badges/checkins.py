"""Verified event check-ins: the CRM bridge runner and the one reader for event rules.

Two sources hold check-ins:

- ``VolunteerAttendance``, written by ``receipts.ingest_receipt`` (the manual
  ``sync_volunteer_attendance`` command, organiser corrections and this bridge).
- ``crm.EventRegistration.checked_in_at``, stored by the scheduled Luma guest
  sync against CRM contacts, not accounts.

``run_crm_checkin_bridge`` ingests CRM check-ins on or after
``COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM`` as attendance receipts,
using the same receipt key as the manual command so the two dedupe. Older CRM
check-ins are never ingested (ingestion can pay the first-event reward); event
rules read them through ``verified_checkins`` instead, read-only.

Account matching is at least the manual command's standard: a verified primary
email or a verified alias, an active account and a verified, unrevoked Chat
device. ``crm.luma_sync.users_by_email`` is not used, because it matches
aliases whatever their ``verified_at``.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time
from heapq import merge
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import CharField, Exists, F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Cast, Coalesce, Concat, Least, Lower, NullIf
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from ..access import VolunteerError, community_id, flag

MELBOURNE = ZoneInfo("Australia/Melbourne")
BRIDGE_RULE_ID = "bridge.crm_checkins"
BRIDGE_RULE_VERSION = 1
PAGE_SIZE = 500
#: Rows per keyset read of the full check-in history (backfill, tier counts).
HISTORY_CHUNK = 500
THROTTLE_KEY = "community_chat:volunteer:crm_checkin_bridge"

NO_ACCOUNT = "no_account"
UNVERIFIED_EMAIL = "unverified_email"
NO_CHAT_DEVICE = "no_chat_device"

REGISTRATION_FIELDS = (
    "pk", "checked_in_at", "luma_guest_id", "event__luma_event_id", "contact__user_id",
    "contact__email", "updated_at",
)


@dataclass(frozen=True)
class Checkin:
    """One verified check-in. ``source`` is ``attendance`` or ``crm``; ``pk`` is that row's pk."""

    user_id: int
    event_id: str
    checked_in_at: datetime
    source: str
    pk: object


def auto_sync_from():
    """The aware start of ``..._ATTENDANCE_AUTO_SYNC_FROM`` (Melbourne midnight), or None.

    The setting is an ISO date. An aware ISO timestamp is also accepted. Empty
    or invalid means the bridge stays off and every CRM check-in is history.
    """
    value = getattr(settings, "COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM", "")
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        day = parse_date(value)
    except ValueError:
        day = None
    if day is not None:
        return datetime.combine(day, time.min, tzinfo=MELBOURNE)
    try:
        moment = parse_datetime(value)
    except ValueError:
        return None
    if moment is None or timezone.is_naive(moment):
        return None
    return moment


def _linked_ids(user_ids):
    """Active accounts among ``user_ids`` with a verified, unrevoked Chat device."""
    from community_chat.models import CommunityChatDevice

    ids = {user_id for user_id in user_ids if user_id is not None}
    if not ids:
        return set()
    return set(
        CommunityChatDevice.objects.filter(
            user_id__in=ids, user__is_active=True, status="verified", revoked_at__isnull=True,
        ).values_list("user_id", flat=True)
    )


def _email_matches(emails):
    """Map lowercase email to ``(user_id, verified)`` for primary emails and aliases.

    A verified match wins over an unverified one, and a primary email over an alias.
    """
    from core.models import UserEmailAlias

    wanted = {email.strip().lower() for email in emails if isinstance(email, str) and email.strip()}
    if not wanted:
        return {}
    found = {}
    for user_id, email_key, verified_at in (
        get_user_model().objects.annotate(email_key=Lower("email"))
        .filter(email_key__in=wanted).values_list("pk", "email_key", "email_verified_at")
    ):
        found[email_key] = (user_id, verified_at is not None)
    for user_id, email_key, verified_at in (
        UserEmailAlias.objects.annotate(email_key=Lower("email"))
        .filter(email_key__in=wanted).values_list("user_id", "email_key", "verified_at")
    ):
        current = found.get(email_key)
        if current is None or (not current[1] and verified_at is not None):
            found[email_key] = (user_id, verified_at is not None)
    return found


def verified_users_by_email(emails):
    """Map lowercase email to account id, for verified primary emails and verified aliases only."""
    return {email: user_id for email, (user_id, verified) in _email_matches(emails).items() if verified}


def match_registrations(rows):
    """Resolve CRM registration rows to accounts in a fixed number of queries.

    ``rows`` are ``values()`` dicts with ``pk``, ``contact__user_id`` and
    ``contact__email``. Returns ``{row pk: user_id or reason}`` where the reason
    is ``no_account``, ``unverified_email`` or ``no_chat_device``. A contact
    linked to an account uses that account only, and its primary email must be
    verified. Otherwise the contact's email must match a verified primary
    email or a verified alias.
    """
    rows = list(rows)
    linked = {row["contact__user_id"] for row in rows if row.get("contact__user_id")}
    verified_linked = set(
        get_user_model().objects.filter(pk__in=linked, email_verified_at__isnull=False)
        .values_list("pk", flat=True)
    ) if linked else set()
    by_email = _email_matches(row.get("contact__email") for row in rows if not row.get("contact__user_id"))
    candidates = {}
    for row in rows:
        user_id = row.get("contact__user_id")
        if user_id:
            candidates[row["pk"]] = user_id if user_id in verified_linked else UNVERIFIED_EMAIL
            continue
        match = by_email.get((row.get("contact__email") or "").strip().lower())
        if match is None:
            candidates[row["pk"]] = NO_ACCOUNT
        else:
            candidates[row["pk"]] = match[0] if match[1] else UNVERIFIED_EMAIL
    devices = _linked_ids(value for value in candidates.values() if isinstance(value, int))
    return {
        pk: (value if not isinstance(value, int) or value in devices else NO_CHAT_DEVICE)
        for pk, value in candidates.items()
    }


def _bridge_state(now):
    from ..models import BadgeRuleState

    state, _ = BadgeRuleState.objects.get_or_create(
        community=community_id(), rule_id=BRIDGE_RULE_ID,
        defaults=dict(rule_version=BRIDGE_RULE_VERSION, initialised_at=now, cursor_mode="live"),
    )
    return state


def _bridge_candidates(start):
    from crm.models import EventRegistration

    return EventRegistration.objects.filter(
        checked_in_at__isnull=False, removed_at__isnull=True, checked_in_at__gte=start,
    )


def _page(start, state):
    query = _bridge_candidates(start)
    if state.cursor_at is not None:
        after = Q(updated_at__gt=state.cursor_at)
        if state.cursor_pk:
            pk = query.model._meta.pk.to_python(state.cursor_pk)
            after |= Q(updated_at=state.cursor_at, pk__gt=pk)
        query = query.filter(after)
    return list(query.order_by("updated_at", "pk").values(*REGISTRATION_FIELDS)[:PAGE_SIZE])


def _unmatched_page(start, state):
    """Revisit prior check-ins when account links or devices arrive after CRM sync."""
    from ..models import VolunteerSourceReceipt

    receipts = VolunteerSourceReceipt.objects.filter(community=community_id(), source_key=OuterRef("receipt_key"))
    query = _bridge_candidates(start).exclude(luma_guest_id="").annotate(receipt_key=Concat(
        Value("luma:"), F("event__luma_event_id"), Value(":"), F("luma_guest_id"),
    )).filter(~Exists(receipts))
    if state.state_scan_pk:
        query = query.filter(pk__gt=query.model._meta.pk.to_python(state.state_scan_pk))
    return list(query.order_by("pk").values(*REGISTRATION_FIELDS)[:PAGE_SIZE])


def _ingest(row, user_id):
    from ..receipts import ingest_receipt

    event_id = str(row["event__luma_event_id"])
    guest_id = str(row["luma_guest_id"] or user_id)
    checked_in = row["checked_in_at"].isoformat()
    return ingest_receipt(dict(
        origin="luma",
        kind="attendance",
        actor_id=user_id,
        source_key=f"{event_id}:{guest_id}",
        source={"event_id": event_id, "source_id": guest_id},
        occurred_at=checked_in,
        metadata={"checked_in_at": checked_in},
    ))


def run_crm_checkin_bridge(now=None):
    """Scheduler runner: bridge new CRM check-ins to verified accounts' attendance.

    Gated by ``COMMUNITY_CHAT_VOLUNTEER_ENABLED``, ``..._ATTENDANCE_ENABLED``,
    ``..._ATTENDANCE_AUTO_SYNC_ENABLED`` and a valid ``..._AUTO_SYNC_FROM``.
    Throttled to once per ``CRM_LUMA_SYNC_INTERVAL_SECONDS``, at most
    ``PAGE_SIZE`` rows a tick, keyset on ``(updated_at, pk)``. Each row runs in
    its own savepoint. Unexpected row errors leave the checkpoint in place
    for replay while successful rows remain durable. Never raises or reports ``failed``.
    """
    if not (flag("enabled") and flag("attendance_enabled") and flag("attendance_auto_sync_enabled")):
        return {"status": "disabled", "reason": "flag_off"}
    start = auto_sync_from()
    if start is None:
        return {"status": "disabled", "reason": "auto_sync_from_unset"}
    try:
        claimed = cache.add(THROTTLE_KEY, 1, timeout=settings.CRM_LUMA_SYNC_INTERVAL_SECONDS)
    except Exception:  # an unreachable cache must not fail the shared scheduler
        return {"status": "not_yet", "reason": "cache_unavailable"}
    if not claimed:
        return {"status": "not_yet", "reason": "throttled"}
    now = now or timezone.now()
    bridged, skipped, row_errors = 0, Counter(), Counter()
    full_page = False
    try:
        state = _bridge_state(now)
        rows = _page(start, state)
        full_page = len(rows) == PAGE_SIZE
        rescan = not rows
        if rescan:
            rows = _unmatched_page(start, state)
        matches = match_registrations(rows)
        last = None
        try:
            for row in rows:
                last = row
                user_id = matches.get(row["pk"], NO_ACCOUNT)
                if not isinstance(user_id, int):
                    skipped[user_id] += 1
                    continue
                try:
                    with transaction.atomic():
                        _ingest(row, user_id)
                    bridged += 1
                except VolunteerError as exc:
                    skipped[exc.code] += 1
                except Exception as exc:  # one bad row must not stop the page
                    row_errors[type(exc).__name__] += 1
        finally:
            if rescan and not row_errors:
                state.state_scan_pk = str(last["pk"]) if len(rows) == PAGE_SIZE else ""
            elif last is not None and not row_errors:
                state.cursor_at, state.cursor_pk = last["updated_at"], str(last["pk"])
            if last is not None:
                state.last_hit_at = now if bridged else state.last_hit_at
            state.last_run_at = now
            state.last_error_code = next(iter(row_errors), "")[:64]
            state.save(update_fields=[
                "cursor_at", "cursor_pk", "state_scan_pk", "last_hit_at", "last_run_at", "last_error_code", "updated_at",
            ])
    except Exception as exc:  # a page-level fault returns partial, never raises
        row_errors[type(exc).__name__] += 1
        full_page = False
    if full_page:
        # More rows are waiting: let the next tick read them, not the next interval.
        try:
            cache.delete(THROTTLE_KEY)
        except Exception:
            pass
    return {
        "status": "partial" if row_errors else "completed",
        "bridged": bridged,
        "skipped": dict(sorted(skipped.items())),
        "row_errors": dict(sorted(row_errors.items())),
    }


def _keyset_chunks(query, fields, chunk=None):
    """Yield ``values()`` pages of ``query`` on a ``(checked_in_at, pk)`` keyset, ``chunk`` rows each.

    Each read is bounded, so a full-history scan (the backfill dry run) never
    issues one unlimited query.
    """
    size = chunk or HISTORY_CHUNK
    last = None
    while True:
        page = query
        if last is not None:
            page = page.filter(Q(checked_in_at__gt=last[0]) | Q(checked_in_at=last[0], pk__gt=last[1]))
        rows = list(page.order_by("checked_in_at", "pk").values(*fields)[:size])
        if rows:
            yield rows
        if len(rows) < size:
            return
        last = (rows[-1]["checked_in_at"], rows[-1]["pk"])


def _history_rows(user_ids, until):
    """CRM check-ins before ``AUTO_SYNC_FROM`` (all of them while it is unset), matched to accounts."""
    from crm.models import EventRegistration

    query = EventRegistration.objects.filter(checked_in_at__isnull=False, removed_at__isnull=True)
    start = auto_sync_from()
    if start is not None:
        query = query.filter(checked_in_at__lt=start)
    if until is not None:
        query = query.filter(checked_in_at__lt=until)
    if user_ids is not None:
        ids = set(user_ids)
        if not ids:
            return []
        from core.models import UserEmailAlias

        emails = set(
            get_user_model().objects.filter(pk__in=ids, email_verified_at__isnull=False)
            .annotate(email_key=Lower("email")).values_list("email_key", flat=True)
        ) | set(
            UserEmailAlias.objects.filter(user_id__in=ids, verified_at__isnull=False)
            .annotate(email_key=Lower("email")).values_list("email_key", flat=True)
        )
        query = query.filter(Q(contact__user_id__in=ids) | Q(contact__user__isnull=True, contact__email__in=emails))
    for rows in _keyset_chunks(query, REGISTRATION_FIELDS):
        # Accounts are resolved per chunk: a row's match depends on that row only.
        matches = match_registrations(rows)
        for row in rows:
            user_id = matches.get(row["pk"])
            if isinstance(user_id, int) and (user_ids is None or user_id in user_ids):
                yield Checkin(user_id, str(row["event__luma_event_id"]), row["checked_in_at"], "crm", row["pk"])


def recent_member_checkins(user, *, until, limit, event_ids=None):
    """Read the newest verified events for one member, with the earliest check-in per event."""
    from core.models import UserEmailAlias
    from crm.models import EventRegistration

    recorded = attendance_queryset().filter(user=user, checked_in_at__lt=until)
    if event_ids is not None:
        recorded = recorded.filter(event_id__in=event_ids)

    history = EventRegistration.objects.none()
    if user.pk in _linked_ids((user.pk,)):
        emails = set(UserEmailAlias.objects.filter(user=user, verified_at__isnull=False)
                     .annotate(email_key=Lower("email")).values_list("email_key", flat=True))
        if user.email_verified_at and user.email:
            emails.add(user.email.lower())
        own_emails = [email for email, user_id in verified_users_by_email(emails).items()
                      if user_id == user.pk]
        identity = Q(contact__user__isnull=True, contact__email__in=own_emails)
        if user.email_verified_at:
            identity |= Q(contact__user=user)
        cutoff = auto_sync_from()
        history = EventRegistration.objects.filter(
            identity, event__luma_event_id__gt="", checked_in_at__lt=min(cutoff, until) if cutoff else until,
            removed_at__isnull=True,
        )
        if event_ids is not None:
            history = history.filter(event__luma_event_id__in=event_ids)

    crm_date = history.filter(event__luma_event_id=OuterRef("event_id")).order_by(
        "checked_in_at", "pk",
    ).values("checked_in_at")[:1]
    recorded_rows = recorded.annotate(
        effective_at=Coalesce(Least("checked_in_at", Subquery(crm_date)), "checked_in_at"),
    ).order_by("-effective_at", "-event_id").values_list("pk", "event_id", "effective_at")[:limit]
    results = [Checkin(user.pk, event, at, "attendance", pk) for pk, event, at in recorded_rows]

    # A CRM registration only contributes a separate event when there is no
    # attendance record. Multiple contact aliases for one event share its first
    # verified registration.
    earlier = history.filter(event_id=OuterRef("event_id")).filter(
        Q(checked_in_at__lt=OuterRef("checked_in_at"))
        | Q(checked_in_at=OuterRef("checked_in_at"), pk__lt=OuterRef("pk")),
    )
    history_rows = history.exclude(Exists(earlier)).exclude(
        Exists(recorded.filter(event_id=OuterRef("event__luma_event_id"))),
    ).order_by("-checked_in_at", "-event__luma_event_id").values_list(
        "pk", "event__luma_event_id", "checked_in_at",
    )[:limit]
    results.extend(Checkin(user.pk, event, at, "crm", pk) for pk, event, at in history_rows)
    return sorted(results, key=lambda row: (row.checked_in_at, row.event_id), reverse=True)[:limit]


def _attendance_rows(user_ids, until):
    query = attendance_queryset()
    if user_ids is not None:
        query = query.filter(user_id__in=set(user_ids))
    if until is not None:
        query = query.filter(checked_in_at__lt=until)
    return (
        Checkin(row["user_id"], row["event_id"], row["checked_in_at"], "attendance", row["pk"])
        for rows in _keyset_chunks(query, ("user_id", "event_id", "checked_in_at", "pk"))
        for row in rows
    )


def attendance_queryset():
    """Read attendance while respecting a withdrawal of its verified Luma source."""
    from crm.models import EventRegistration
    from ..models import VolunteerAttendance

    # A staff-verified check-in has independent provenance. A Luma-derived
    # row is invalid only when the matching registration has been withdrawn.
    guest = Coalesce(NullIf(F("luma_guest_id"), Value("")), Cast(OuterRef("user_id"), CharField()))
    withdrawn = (EventRegistration.objects.filter(event__luma_event_id=OuterRef("event_id"))
                 .filter(Q(removed_at__isnull=False) | Q(checked_in_at__isnull=True))
                 .annotate(receipt_key=Concat(Value("luma:"), F("event__luma_event_id"), Value(":"), guest))
                 .filter(receipt_key=OuterRef("source_id")))
    query = VolunteerAttendance.objects.filter(community=community_id())
    return query.exclude(Q(verifier_id__isnull=True) & Exists(withdrawn))


def verified_checkins(user_ids=None, *, until=None):
    """Every verified check-in, from both sources, deduped on (user, Luma event id).

    The same sources are read in every mode, so counts from the backfill and
    from a live reversal pass agree. Pre-``AUTO_SYNC_FROM`` CRM check-ins are
    read only, never ingested, so they pay nothing. The earliest check-in wins
    a duplicate. ``user_ids`` limits the members (None means all); ``until``
    excludes check-ins at or after it. Ordered by ``(checked_in_at, user_id)``.
    """
    return sorted(iter_verified_checkins(user_ids, until=until),
                  key=lambda item: (item.checked_in_at, item.user_id, str(item.pk)))


def iter_verified_checkins(user_ids=None, *, until=None, per_member=None):
    """Iterate the earliest entry for each event in time order, optionally limited per member."""
    ids = None if user_ids is None else set(user_ids)
    seen = defaultdict(set)
    for item in merge(_attendance_rows(ids, until), _history_rows(ids, until),
                      key=lambda item: item.checked_in_at):
        events = seen[item.user_id]
        if item.event_id not in events and (per_member is None or len(events) < per_member):
            events.add(item.event_id)
            yield item


def crm_history_checkins(user_ids, *, until=None):
    """Pre-``AUTO_SYNC_FROM`` CRM check-ins of ``user_ids`` (read only, never ingested)."""
    return _history_rows(set(user_ids), until)


def checkin_counts(user_ids, *, until=None):
    """``{user_id: distinct events checked in}`` from both sources (tiers and "is this their first")."""
    return dict(Counter(item.user_id for item in iter_verified_checkins(user_ids, until=until)))


def changed_attendees(after, until, limit):
    """Page attendance changes by write time, including check-ins recorded late."""
    from ..models import VolunteerAttendance
    from .rules.base import keyset, page

    query = VolunteerAttendance.objects.filter(community=community_id(), checked_in_at__lt=until)
    rows = list(keyset(query, "updated_at", after, until).values("pk", "user_id", "updated_at")[:limit + 1])
    changes, cursor, more = page(rows, limit, "updated_at")
    return {row["user_id"] for row in changes}, cursor, more


def scan_attendance(*, after_at=None, after_pk=None, until=None, limit=PAGE_SIZE):
    """Historical attendance page in earned order using a typed check-in cursor."""
    from ..models import VolunteerAttendance

    query = attendance_queryset()
    if after_at is not None:
        after = Q(checked_in_at__gt=after_at)
        if after_pk is not None:
            after |= Q(checked_in_at=after_at, pk__gt=VolunteerAttendance._meta.pk.to_python(after_pk))
        else:
            after = Q(checked_in_at__gte=after_at)
        query = query.filter(after)
    if until is not None:
        query = query.filter(checked_in_at__lt=until)
    return [
        Checkin(user_id, event_id, checked_in_at, "attendance", pk)
        for user_id, event_id, checked_in_at, pk in query.order_by("checked_in_at", "pk")
        .values_list("user_id", "event_id", "checked_in_at", "pk")[:limit]
    ]
