"""One always-on "founder stuck" alert: an article that stopped and that its founder can do nothing about.

The founder's latest article run stopped (failed, blocked, stopped or denied) more than six hours ago (two hours with
``ARTICLES_STAFF_ESCALATION_LADDER_ENABLED``) with no founder action and no scheduled self-heal retry. A stop that
nothing automatic will fix is told after a few minutes.

Each condition queues one ``founder_stuck`` receipt through the shared
founder-journey alert store, keyed by the run and the kind of stop,
so a founder gets one alert per condition until it changes. Delivery reuses the
ops Slack channel (``CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID``) and its three-attempt
cap. The Slack text names the founder and the startup, the step, the failure code
and its registry description, how long it has been stuck, and the staff console
link. Names are read at send time and never stored in the receipt.

The sweep looks back ``LOOKBACK`` (90 days), whatever ``ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE`` says.

Scheduler safety (the 10 Nov 2026 OOM, fixed by #1325): the sweep runs at most
once per ``SWEEP_INTERVAL_SECONDS``, every query has a row limit, filters on
indexed columns (``workflow``/``status``) and reads only scalar
columns and single JSON keys, never a whole ``result`` document.
It reads two pages a pass: the newest rows, so a fresh stop alerts at
once, and the next page of a cursor that walks the whole window oldest first,
so rows that are already alerted or Your turn can never hide an older stuck
founder. Receipts are read only for the organisations in this pass's candidates
plus those still holding a pending ``founder_stuck`` receipt (kept in the cache),
so a failed Slack post is retried even after its condition leaves the window.

``ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED`` is a kill switch that defaults on.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from workflow_runs.models import ContentFactoryRun

from . import founder_journey_alerts as alerts
from .vibe_marketing_workflows import living_runs

logger = logging.getLogger(__name__)

STUCK_REASON = "founder_stuck"
SWEEP_INTERVAL_SECONDS = 600
THROTTLE_KEY = "founder_stuck_alerts:last_sweep"
# Rows read per condition query, and new alerts queued or delivered per sweep.
QUERY_LIMIT = 50
MAX_ALERTS_PER_SWEEP = 25
# Stops older than this are history, not a founder waiting now.
LOOKBACK = timedelta(days=90)
# Plan 7.6 escalation ladder: a failed run reaches staff within two hours once
# ARTICLES_STAFF_ESCALATION_LADDER_ENABLED is on. Until then (shadow, plan 7.5
# rule 7) the earlier six-hour wait holds; see run_stuck_after().
RUN_STUCK_AFTER = timedelta(hours=2)
SHADOW_RUN_STUCK_AFTER = timedelta(hours=6)
# Plan F4: a stop no automatic path will fix (registry class "unsupported", or
# a missing or generic code) is a staff task within minutes, not hours. The
# short wait lets a booked self-heal attempt or a founder retry land first.
NO_PATH_STUCK_AFTER = timedelta(minutes=5)


def escalation_ladder_enabled() -> bool:
    """``ARTICLES_STAFF_ESCALATION_LADDER_ENABLED`` (plan F10, default off: shadow).

    Off, the sweep keeps the six-hour failed-run wait and only logs the owner
    escalations it would queue. On, a failed run alerts after two hours and a
    stop still waiting on us after 48 hours queues one owner escalation.
    """
    return bool(getattr(settings, "ARTICLES_STAFF_ESCALATION_LADDER_ENABLED", False))


def run_stuck_after() -> timedelta:
    """How long a stopped run waits before its stuck alert, under the current switch."""
    return RUN_STUCK_AFTER if escalation_ladder_enabled() else SHADOW_RUN_STUCK_AFTER


CURSOR_KEY = "founder_stuck_alerts:cursor:{kind}"
PENDING_ORGS_KEY = "founder_stuck_alerts:pending_organizations"
CURSOR_TIMEOUT_SECONDS = 7 * 24 * 3600
MAX_PENDING_ORGANIZATIONS = 500

RUN_STOP_STATUSES = ("failed", "blocked", "stopped", "denied")

STEP_LABELS = {
    "article_generation": "Writing an article",
    "confirmed_topic": "Writing an article",
    "direct_generate": "Writing an article",
}
STOPPED = "The latest run stopped and the founder has nothing to press."
MAX_NAME_LENGTH = 80


@dataclass(frozen=True)
class StuckCondition:
    """One stuck founder condition; ``slot`` is its dedupe identity."""

    organization_id: int
    slot: str
    kind: str
    step: str
    code: str
    stuck_since: datetime
    details: dict = field(default_factory=dict)


def run_founder_stuck_alert_sweep(now=None) -> dict:
    """Queue new stuck-founder alerts and deliver pending ones; one bounded pass every 10 minutes."""
    if not getattr(settings, "ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED", True):
        return {"status": "disabled"}
    now = now or timezone.now()
    if not cache.add(THROTTLE_KEY, now.isoformat(), SWEEP_INTERVAL_SECONDS):
        return {"status": "throttled"}
    conditions = find_stuck_conditions(now=now)
    # Plan 7.6: anything still waiting on us after 48 hours escalates to the owner once, on this channel.
    from .staff_escalation import owner_escalations
    owner = owner_escalations(conditions, now=now)
    shadow = {}
    if escalation_ladder_enabled():
        conditions = [*conditions, *owner]
    else:
        # Shadow (plan 7.5 rule 7): count what would be sent; queue nothing new.
        shadow = {"owner_escalations_shadow": len(owner)}
        if owner:
            logger.info("founder_stuck_owner_escalation_shadow count=%s", len(owner))
    organization_ids = {condition.organization_id for condition in conditions}
    queued = _queue(conditions, organization_ids=organization_ids)
    delivered = _deliver_pending(now=now, organization_ids=organization_ids)
    return {"status": "completed", "candidates": len(conditions), "queued": queued, **shadow, **delivered}


def _deliver_pending(*, now, organization_ids) -> dict:
    """Deliver pending stuck receipts for this pass's organisations and every one still waiting from earlier passes.

    The waiting set lives in the cache and is capped. When it is missing (a cold
    cache), one pass reads every organisation's receipts to rebuild it; that is
    the same read the founder-journey sweep makes on every tick.
    """
    remembered = cache.get(PENDING_ORGS_KEY)
    if remembered is None:
        scope = None
    else:
        scope = set(organization_ids) | {pk for pk in remembered if isinstance(pk, int)}
    if scope is not None and not scope:
        return {"sent": 0, "unconfigured": 0, "undelivered": 0}
    delivered = alerts._deliver(now=now, limit=MAX_ALERTS_PER_SWEEP, organization_ids=scope, reasons={STUCK_REASON})
    waiting = sorted({target.organization_id for target, _ in alerts._pending_targets(scope, {STUCK_REASON})})
    cache.set(PENDING_ORGS_KEY, waiting[:MAX_PENDING_ORGANIZATIONS], None)
    return delivered


@dataclass(frozen=True)
class Scope:
    """How far detection looks. Alerts wait and page through 90 days; the staff console sees every stop now."""

    organization_ids: frozenset | None = None
    # None: the switch decides (run_stuck_after()); the console passes zero.
    run_stuck_after: timedelta | None = None
    lookback: timedelta | None = LOOKBACK
    limit: int | None = QUERY_LIMIT
    # Plan F1: marked test organisations, never read as stuck founders.
    excluded_organization_ids: frozenset = frozenset()
    # False reads the newest page only and never moves the alert sweep's cursor
    # (the daily founder-health report, F9).
    cursor: bool = True
    # When a list is given, each kind whose bounded head page came back full is
    # appended to it (the report's truncation line). Never part of equality.
    full_pages: list | None = field(default=None, compare=False, hash=False)


def find_stuck_conditions(*, now) -> list[StuckCondition]:
    """The stuck conditions in this pass's bounded pages: the newest rows plus the cursor's next page, per kind."""
    from .founder_test_orgs import test_organization_ids
    return _stopped_runs(now=now, scope=Scope(excluded_organization_ids=test_organization_ids()))


def stuck_conditions_by_organization(organization_ids, *, now) -> dict[int, list[StuckCondition]]:
    """The staff console's view: every current stop for these organisations, with no waiting period.

    Scoped to the given organisations, so each query returns at most a few rows
    per organisation (only the newest run).
    """
    ids = frozenset(pk for pk in organization_ids if pk is not None)
    if not ids:
        return {}
    found = {}
    for condition in _stopped_runs(now=now, scope=Scope(organization_ids=ids, run_stuck_after=timedelta(0), lookback=None, limit=None)):
        found.setdefault(condition.organization_id, []).append(condition)
    return found


def _pages(queryset, scope, *, kind, pk_field) -> list[dict]:
    """The rows to read this pass: all of them for the console, two bounded pages for the alert.

    The head page (newest ``updated_at`` first) catches a fresh stop at once. The
    cursor page continues, oldest first, from where the last pass stopped, and
    starts again from the oldest row once it reaches the end. So every row in the
    window is read within a bounded number of passes, however many newer rows are
    already alerted or are Your turn.
    """
    if scope.limit is None:
        return list(queryset.order_by("-updated_at", pk_field))
    head = list(queryset.order_by("-updated_at", f"-{pk_field}")[:scope.limit])
    if scope.full_pages is not None and len(head) >= scope.limit:
        scope.full_pages.append(kind)
    if not scope.cursor:
        return head
    key = CURSOR_KEY.format(kind=kind)
    cursor = _cursor(cache.get(key))
    tail = queryset
    if cursor is not None:
        moment, last = cursor
        tail = tail.filter(Q(updated_at__gt=moment) | Q(updated_at=moment, **{f"{pk_field}__gt": last}))
    tail = list(tail.order_by("updated_at", pk_field)[:scope.limit])
    if len(tail) < scope.limit:
        cache.delete(key)
    else:
        cache.set(key, [tail[-1]["updated_at"].isoformat(), tail[-1][pk_field]], CURSOR_TIMEOUT_SECONDS)
    seen, rows = set(), []
    for row in (*head, *tail):
        if row[pk_field] not in seen:
            seen.add(row[pk_field])
            rows.append(row)
    return rows


def _cursor(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2 or not isinstance(value[1], int):
        return None
    moment = alerts._timestamp(value[0])
    return (moment, value[1]) if moment else None


def stuck_alert_id(condition: StuckCondition) -> str:
    """The receipt id, which is also the Slack client_msg_id."""
    return alerts.founder_journey_alert_id(organization_id=condition.organization_id, alert_reason=STUCK_REASON,
                                           slot=condition.slot)


# --- Detection ---------------------------------------------------------------

RUN_FIELDS = ("pk", "run_id", "organization_id", "workflow", "status", "updated_at",
              "result__error_code", "result__failure_code", "result__failure__code",
              "result__failure__action__id", "result__failure__action_id", "result__action_id",
              "result__self_heal_v1__next_at", "result__self_heal_v1__capped", "result__self_heal_v1__stop__code",
              "result__article_terminal_refund__settlement_reason")


def _stopped_articles():
    """The article runs that stopped. Those that wrote for the older website setup are history."""
    return ContentFactoryRun.objects.filter(living_runs(), workflow__in=alerts.ARTICLE_WORKFLOWS, status__in=RUN_STOP_STATUSES,
                                            organization__isnull=False)


def _stopped_runs(*, now, scope) -> list[StuckCondition]:
    newer = ContentFactoryRun.objects.filter(organization_id=OuterRef("organization_id"), workflow__in=alerts.ARTICLE_WORKFLOWS,
                                             created_at__gt=OuterRef("created_at"))
    wait = run_stuck_after() if scope.run_stuck_after is None else scope.run_stuck_after
    rows = _stopped_articles().filter(updated_at__lte=now - wait)
    if scope.lookback is not None:
        rows = rows.filter(updated_at__gte=now - scope.lookback)
    if scope.organization_ids is not None:
        rows = rows.filter(organization_id__in=scope.organization_ids)
    if scope.excluded_organization_ids:
        rows = rows.exclude(organization_id__in=sorted(scope.excluded_organization_ids))
    rows = _pages(rows.filter(alerts.founder_run_q())
                  .exclude(Exists(newer)).values(*RUN_FIELDS), scope, kind="runs", pk_field="pk")
    conditions = [condition for condition in (_run_condition(row, now=now) for row in rows) if condition]
    if scope.run_stuck_after is None and escalation_ladder_enabled() and wait > NO_PATH_STUCK_AFTER:
        conditions.extend(_fresh_no_path_stops(now=now, wait=wait, scope=scope, newer=newer,
                                               seen={item.slot for item in conditions}))
    return conditions


def _run_condition(row, *, now) -> StuckCondition | None:
    code = _run_code(row)
    if _founder_has_next_action(row, code) or _self_heal_scheduled(row, now=now) or _self_heal_stopped(row):
        return None
    return StuckCondition(
        organization_id=row["organization_id"], slot=f"run-{row['pk']}-{row['status']}", kind="run_stopped",
        step=row["workflow"], code=code, stuck_since=row["updated_at"],
        details={"run_id": str(row["run_id"]), "run_status": row["status"]})


def _fresh_no_path_stops(*, now, wait, scope, newer, seen) -> list[StuckCondition]:
    """Plan F4: stops younger than the usual wait that nothing automatic will fix.

    One bounded page, newest first, of runs stopped between ``NO_PATH_STUCK_AFTER``
    and the usual wait. The same slot as the usual alert, so a run alerted here
    is not alerted again when it ages into the usual window.
    """
    rows = _stopped_articles().filter(updated_at__gt=now - wait, updated_at__lte=now - NO_PATH_STUCK_AFTER)
    if scope.organization_ids is not None:
        rows = rows.filter(organization_id__in=scope.organization_ids)
    if scope.excluded_organization_ids:
        rows = rows.exclude(organization_id__in=sorted(scope.excluded_organization_ids))
    rows = rows.filter(alerts.founder_run_q()).exclude(Exists(newer)).values(*RUN_FIELDS)
    conditions = []
    for row in rows.order_by("-updated_at", "-pk")[:scope.limit or QUERY_LIMIT]:
        if not _no_automatic_path(_run_code(row)):
            continue
        condition = _run_condition(row, now=now)
        if condition and condition.slot not in seen:
            conditions.append(condition)
    return conditions


def _no_automatic_path(code) -> bool:
    """No retry, repair or next approach will run: an unknown, generic or unsupported stop."""
    from .no_generic_stop import GENERIC_CODES
    if not code or code.upper() in GENERIC_CODES:
        return True
    entry = _registry_entry(code)
    return entry is None or entry.get("failure_class") == "unsupported"


def _run_code(row) -> str:
    for key in ("result__error_code", "result__failure_code", "result__failure__code"):
        value = row.get(key)
        if isinstance(value, str) and alerts.SAFE_CODE.fullmatch(value.strip()):
            return value.strip()
    return ""


def _founder_has_next_action(row, code) -> bool:
    """A named founder action, a registry stop the founder can fix, or an article they can start anew is not stuck."""
    from founder_articles.unwritten import REASON
    if row.get("result__article_terminal_refund__settlement_reason") == REASON:
        return True
    for key in ("result__failure__action__id", "result__failure__action_id", "result__action_id"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return True
    entry = _registry_entry(code)
    if not (entry and entry.get("failure_class") == "needs_user"):
        return False
    # The staff console's rule: a retired or unknown action id is no ask.
    from .registry_policy import canonical_action_id
    return canonical_action_id(entry.get("action_id")) is not None


def _self_heal_scheduled(row, *, now) -> bool:
    """Self-heal has a future retry booked and is not capped, so the run is not stuck yet."""
    moment = alerts._timestamp(row.get("result__self_heal_v1__next_at"))
    return bool(moment and moment > now and not row.get("result__self_heal_v1__capped"))


def _self_heal_stopped(row) -> bool:
    """Self-heal recorded its own capped stop and already raised ``self_heal_capped`` for it (B2)."""
    value = row.get("result__self_heal_v1__stop__code")
    return isinstance(value, str) and bool(value)


def _registry_entry(code):
    if not code:
        return None
    from .website_failure_contract import load_registry
    registry = load_registry()
    return registry["by_code_v2"].get(code) or registry["by_code"].get(code)


# --- Queueing ----------------------------------------------------------------

def _queue(conditions, *, organization_ids) -> int:
    """Queue each condition once; receipts are read only for these organisations."""
    if not conditions:
        return 0
    from organizations.models import Organization
    known = {organization_id: set(receipts) for organization_id, receipts in alerts._receipt_index(organization_ids)}
    fresh = [c for c in conditions if stuck_alert_id(c) not in known.get(c.organization_id, ())]
    fresh = fresh[:MAX_ALERTS_PER_SWEEP]
    organizations = Organization.objects.only("pk", "billing_user_id").in_bulk({c.organization_id for c in fresh})
    queued = 0
    for condition in fresh:
        organization = organizations.get(condition.organization_id)
        if organization is None:
            continue
        details = {**condition.details, "step": condition.step, "kind": condition.kind, "item": "article",
                   "stuck_since_at": condition.stuck_since.isoformat()}
        if condition.code:
            details["code"] = condition.code
        alerts.queue_founder_journey_alert(organization=organization, alert_reason=STUCK_REASON, details=details,
                                           slot=condition.slot)
        queued += 1
    return queued


# --- Plain descriptions ------------------------------------------------------

def describe(condition: StuckCondition, *, now) -> dict:
    """The staff console's stuck reason: step, code, its registry description, and since when."""
    entry = _registry_entry(condition.code)
    return {"kind": condition.kind, "step": condition.step,
            "stepLabel": STEP_LABELS.get(condition.step, condition.step),
            "code": condition.code or None,
            "description": (entry or {}).get("user_message") or STOPPED,
            "since": condition.stuck_since.isoformat(),
            "stuckMinutes": max(0, int((now - condition.stuck_since).total_seconds() // 60)),
            **{key: value for key, value in condition.details.items()
               if key == "run_id"}}


# --- Slack text --------------------------------------------------------------

def stuck_alert_text(receipt, context) -> str:
    """Plain staff text: who, which startup, which step, why, for how long, and where to look."""
    details = receipt.get("details") if isinstance(receipt.get("details"), dict) else {}
    organization_id = context.get("org_id")
    startup, founder = _names(organization_id)
    code = str(details.get("code") or "")
    entry = _registry_entry(code)
    description = (entry or {}).get("user_message") or STOPPED
    step = STEP_LABELS.get(str(details.get("step") or ""), str(details.get("step") or "Unknown step"))
    parts = [("Escalated to the owner after 48 hours. " if details.get("escalation") == "owner" else "")
             + f"Founder stuck: {founder} at {startup}" + (f" ({context['domain']})." if context.get("domain") else ".")]
    parts.append(f"Step: {step}.")
    parts.append(f"Reason: {code + ': ' if code else ''}{description}")
    since = alerts._timestamp(details.get("stuck_since_at"))
    if since:
        parts.append(f"Stuck for {_duration(timezone.now() - since)}.")
    if details.get("run_id"):
        parts.append(f"Run {alerts._safe(details['run_id'])}.")
    link = staff_console_link(organization_id)
    if link:
        parts.append(f"Staff console: {link}")
    parts.append(f"Alert delivery attempt {receipt.get('attempts') or 0} of {alerts.MAX_DELIVERY_ATTEMPTS}.")
    return " ".join(parts)


def staff_console_link(organization_id) -> str:
    base = str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "").rstrip("/")
    return f"{base}/admin/startups/{organization_id}" if base and organization_id else ""


def _names(organization_id) -> tuple[str, str]:
    """The startup and founder names for staff, read at send time."""
    from founder_tools.models import VibeRaisingCompany
    from organizations.models import Organization
    organization = Organization.objects.select_related("billing_user").filter(pk=organization_id).first()
    company = (VibeRaisingCompany.objects.select_related("profile__user").filter(organization_id=organization_id)
               .order_by("created_at", "pk").first())
    startup = (company.name if company and company.name else getattr(organization, "name", "")) or "an unnamed startup"
    owner = company.profile.user if company else getattr(organization, "billing_user", None)
    founder = (getattr(owner, "full_name", "") or "") if owner else ""
    return _slack_plain(startup), _slack_plain(founder) or "A founder"


def _slack_plain(value) -> str:
    """One line, no Slack control characters, bounded length."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()[:MAX_NAME_LENGTH]
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days} day{'s' if days != 1 else ''}" + (f" {hours} hour{'s' if hours != 1 else ''}" if hours else "")
    if hours:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{minutes} minute{'s' if minutes != 1 else ''}"
