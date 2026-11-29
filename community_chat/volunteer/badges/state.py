"""Access to ``BadgeRuleState``: one cursor and health row per badge rule.

The cursor pk is stored as ``str(pk)`` and read back with the rule's
``pk_field.to_python()``, so integer and UUID pks compare as their own type
(never ``'10' < '9'``). ``cursor_pk=None`` means "from the start of
``cursor_at``" (``ts >= cursor_at``); an empty string is never used as a pk.
"""

from datetime import datetime, time, timedelta

from django.utils import timezone

from ..access import community_id
from ..models import BadgeRuleState
from .rules.base import MELBOURNE

SHADOW = "shadow"
LIVE = "live"


def start_of_local_day(moment):
    """Melbourne midnight at the start of ``moment``'s Melbourne date, as an aware datetime."""
    day = timezone.localtime(moment, MELBOURNE).date()
    return datetime.combine(day, time.min, tzinfo=MELBOURNE)


def state_for(rule, now):
    """The rule's state row, created on its first run with the cursor at the start of yesterday.

    The first report covers one day, not all history (history is the
    backfill's job). A changed rule version is recorded; the cursor is kept.
    """
    state, created = BadgeRuleState.objects.get_or_create(
        community=community_id(), rule_id=rule.id,
        defaults=dict(
            rule_version=rule.version, initialised_at=now, cursor_mode=SHADOW,
            cursor_at=start_of_local_day(now) - timedelta(days=1), cursor_pk=None,
        ),
    )
    if not created and state.rule_version != rule.version:
        state.rule_version = rule.version
        state.save(update_fields=["rule_version", "updated_at"])
    return state


def read_cursor(rule, state):
    """The typed ``(cursor_at, pk)`` cursor, or None before the first row."""
    if state.cursor_at is None:
        return None
    if state.cursor_pk in (None, ""):
        return state.cursor_at, None
    return state.cursor_at, rule.pk_field.to_python(state.cursor_pk)


def cursor_fields(cursor):
    """``(cursor_at, cursor_pk)`` column values for a typed cursor."""
    at, pk = cursor
    return at, (None if pk is None else str(pk))


def apply_mode(state, *, auto_grant):
    """Decide the rule's mode for this run and apply a pending rewind. Returns True when live.

    A rule goes live only when auto-grant is on and its own ``live_from`` is
    set (by the reviewed backfill apply). On its first live run the cursor
    rewinds to ``(live_from, None)``, so everything from ``live_from`` is
    granted. Clearing ``live_from`` takes the rule back to shadow on its next run
    without moving the cursor.
    """
    if auto_grant and state.live_from is not None:
        if state.cursor_mode != LIVE:
            state.cursor_at, state.cursor_pk, state.cursor_mode = state.live_from, None, LIVE
            state.save(update_fields=["cursor_at", "cursor_pk", "cursor_mode", "updated_at"])
        return True
    if state.cursor_mode == LIVE and state.live_from is None:
        state.cursor_mode = SHADOW
        state.save(update_fields=["cursor_mode", "updated_at"])
    return False
