"""The daily badge job: run every rule once a day, then build the day's report.

``run_badge_daily`` is a scheduler runner (``run_scheduled_discovery``). It
never raises and never returns a failure status (``core.scheduling``): rule,
page and row errors are counted by exception class name and give ``partial``.

- Off unless ``COMMUNITY_CHAT_BADGES_DAILY_ENABLED``. Before 07:00 Melbourne it
  returns ``not_yet``; once the day's ``BadgeDigestRun`` is complete it returns
  ``already_ran``; a cache lock stops overlapping ticks (``busy``).
- Each tick gives every registered, non-backfill rule one page of at most
  ``row_cap`` rows (catalogue order), then the reversal pass, inside one
  combined ``PASS_SECONDS`` budget. ``until`` is the start of today in
  Melbourne, so a report always covers "yesterday and before".
- Shadow (the default): nothing is written apart from cursors and the day's
  report row. Hits are previewed with ``validate_grant`` after one bulk
  eligibility check, so a shadow run takes no row lock. A rule is live only
  when ``COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED`` is on and its own
  ``BadgeRuleState.live_from`` is set; then each hit is written in its own
  savepoint.
- The report is built once every rule is caught up, or at the first tick
  after 10:00 (then it says which rules were still catching up). Then the
  day's Slack delivery rows are queued (``delivery.queue_deliveries``); the
  delivery runner sends them. Report rows older than
  ``DIGEST_RETENTION_DAYS`` are deleted when a report is built.
"""

import logging
from collections import Counter
from dataclasses import replace
from datetime import time as clock, timedelta
from time import monotonic

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from ..access import community_id
from ..models import BadgeDigestRun, BadgeRuleState, VolunteerSourceReceipt
from . import keys
from .catalogue import badge_catalogue, definition
from .eligibility import ineligible_ids
from .grants import grant_badge, grant_tier, revoke_badge, revoke_tier, validate_grant
from .proposals import propose_badge
from .rules import REGISTRY
from .rules.base import MELBOURNE, local_date
from .state import LIVE, apply_mode, cursor_fields, read_cursor, start_of_local_day, state_for

logger = logging.getLogger(__name__)

PASS_SECONDS = 60
REVERSAL_PAGE = 500
SECTION_CAP = 200
LOCK_KEY = "badges_daily:lock"
LOCK_SECONDS = 300
START = clock(7, 0)
BUILD_BY = clock(10, 0)
PAYLOAD_VERSION = 1
#: Report rows name members, so they are kept only this many days (02 2.5).
DIGEST_RETENTION_DAYS = 30


def daily_enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_DAILY_ENABLED", False))


def auto_grant_enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED", False))


def delivery_enabled():
    """Whether the job queues the day's Slack deliveries: on with the daily job (02 §7.3, B8)."""
    return daily_enabled()


def ordered_rules():
    """Registered daily rules in catalogue order (the position of their first badge)."""
    position = {badge_id: index for index, badge_id in enumerate(badge_catalogue())}
    rules = [rule for rule in REGISTRY.values() if not getattr(rule, "backfill_only", False)]
    return sorted(rules, key=lambda rule: (min((position.get(b, len(position)) for b in rule.badge_ids),
                                               default=len(position)), rule.id))


def empty_progress():
    """The day's in-progress tallies, kept in ``BadgeDigestRun.payload`` until the report is built."""
    return dict(
        version=PAYLOAD_VERSION, complete=False,
        shadow={}, state_counts={}, ineligible={}, row_errors={}, rule_errors={},
        counts={}, shadow_rules=[], live_rules=[], shadow_completed={},
    )


class _Tally:
    """Per-tick counters, merged into the day's progress once at the end of the tick."""

    def __init__(self):
        self.counts = Counter()
        self.ineligible = Counter()
        self.row_errors = Counter()
        self.rule_errors = {}
        self.shadow = {}           # badge_id -> list of [user_id, tier, awarded_on]
        self.state_counts = Counter()
        self.shadow_rules = set()
        self.shadow_completed = {}
        self.shadow_waiting = set()
        self.live_rules = set()
        self.pending = []


def _held_keys(hits):
    """Existing grant/tier keys for the hits, with their status. One query."""
    wanted = {_key(hit) for hit in hits}
    if not wanted:
        return {}
    return dict(VolunteerSourceReceipt.objects.filter(
        community=community_id(), source_key__in=sorted(wanted),
    ).values_list("source_key", "status"))


def _key(hit):
    if hit.tier is not None:
        return keys.tier_key(hit.user_id, hit.badge_id, hit.tier)
    return keys.grant_key(hit.user_id, hit.badge_id)


def _ineligible(hits):
    """``{(user_id, staff_ok): reason}`` with at most one bulk check per ``staff_ok`` value."""
    groups = {}
    for hit in hits:
        entry = definition(hit.badge_id)
        groups.setdefault(bool(entry and entry["staff_ok"]), set()).add(hit.user_id)
    result = {}
    for staff_ok, user_ids in groups.items():
        for user_id, reason in ineligible_ids(user_ids, staff_ok=staff_ok).items():
            result[(user_id, staff_ok)] = reason
    return result


def _dedupe(hits):
    seen, result = set(), []
    for hit in hits:
        identity = (hit.user_id, hit.badge_id, hit.tier)
        if identity not in seen:
            seen.add(identity)
            result.append(hit)
    return result


def _grant_kwargs(rule, hit):
    extra = {"awarded_on_source": "noticed"} if hit.noticed else None
    return dict(source="auto", awarded_on=local_date(hit.became_true_at), evidence_ref=hit.evidence_ref,
                public_reason=hit.public_reason, public_url=hit.public_url, rule_id=rule.id,
                rule_version=rule.version, extra=extra)


def _write_hit(rule, hit, user):
    kwargs = _grant_kwargs(rule, hit)
    if hasattr(rule, "stale_qualifications") and rule.stale_qualifications([
        (hit.user_id, hit.badge_id, hit.tier, hit.evidence_ref, kwargs["awarded_on"]),
    ]):
        return "evidence_changed"
    if hit.propose:
        result = propose_badge(user, hit.badge_id, rule_id=rule.id, evidence_ref=hit.evidence_ref,
                               public_reason=hit.public_reason, awarded_on=kwargs["awarded_on"])
        return "proposed" if result.status == "created" else result.status
    if hit.tier is not None:
        return grant_tier(user, hit.badge_id, hit.tier, **kwargs).status
    return grant_badge(user, hit.badge_id, **kwargs).status


def _preview(rule, hit, tally):
    """Count one shadow hit. True when it would award."""
    kwargs = _grant_kwargs(rule, hit)
    problem = validate_grant(hit.badge_id, tier=hit.tier, **kwargs)
    if problem is not None:
        tally.counts[problem] += 1
        return False
    tally.counts["would_award"] += 1
    if rule.kind == "state":
        # A wraparound scan writes nothing in shadow, so names would repeat on
        # every wrap: state rules report a count only (4.2).
        tally.state_counts[rule.id] += 1
        return True
    rows = tally.shadow.setdefault(hit.badge_id, [])
    rows.append([hit.user_id, hit.tier, kwargs["awarded_on"].isoformat()])
    return True


#: Live write results that mean the rule found something new.
NEW_RESULTS = frozenset({"created", "reactivated", "proposed"})


def run_rule(rule, *, now, until, auto_grant, tally):
    """One engine pass (4.4) for one rule. Returns ``more`` (the cap was hit).

    Write the remaining hits even when one fails, then keep the page
    checkpoint for replay. Successful writes are idempotent.
    """
    state = state_for(rule, now)
    live = apply_mode(state, auto_grant=auto_grant)
    paused = not live and state.cursor_mode == LIVE
    (tally.live_rules if live else tally.shadow_rules).add(rule.id)
    scan = rule.scan_live if live or paused else rule.scan
    hits, cursor, more = scan(after=read_cursor(rule, state), until=until, limit=rule.row_cap)
    hits = _dedupe(hits)
    if any(hit.noticed for hit in hits):
        hits = [replace(hit, became_true_at=now) if hit.noticed else hit for hit in hits]
    held = _held_keys(hits)
    bad = _ineligible(hits)
    users = {}
    if live:
        users = {uid: get_user_model()(pk=uid) for uid in {hit.user_id for hit in hits}}
    # Only a new hit (not already held, eligible, written or would-award)
    # counts as activity, so a state rule that rescans holders still goes
    # silent in the health check when it finds nobody new.
    fresh, error_code = False, ""
    for hit in hits:
        status = held.get(_key(hit))
        if status == keys.AWARDED or (status is not None and not live):
            tally.counts["exists"] += 1
            continue
        entry = definition(hit.badge_id)
        reason = bad.get((hit.user_id, bool(entry and entry["staff_ok"])))
        if reason is not None:
            tally.ineligible[reason] += 1
            continue
        try:
            if live:
                with transaction.atomic():
                    status = _write_hit(rule, hit, users[hit.user_id])
                tally.counts[status] += 1
                fresh = fresh or status in NEW_RESULTS
            else:
                fresh = _preview(rule, hit, tally) or fresh
        except Exception as exc:  # noqa: BLE001 - one bad row never stops the page
            error_code = type(exc).__name__
            tally.row_errors[error_code] += 1
            logger.warning("badge_rule_row_error rule=%s error_type=%s", rule.id, error_code)
    if not live and not paused and not more and not error_code:
        source_status = getattr(rule, "shadow_source_status", None)
        status = source_status(until) if source_status else "ready"
        if status == "ready":
            tally.shadow_completed[rule.id] = rule.version
        elif status == "waiting":
            tally.shadow_waiting.add(rule.id)
    fields = ["last_run_at", "last_error_code", "updated_at"]
    state.last_run_at, state.last_error_code = now, error_code[:64]
    if cursor is not None and not (paused or error_code):
        state.cursor_at, state.cursor_pk = cursor_fields(cursor)
        fields += ["cursor_at", "cursor_pk"]
    if fresh:
        state.last_hit_at = now
        fields.append("last_hit_at")
    state.save(update_fields=fields)
    return not paused and (more or bool(error_code))


def _holders_page(rule, state):
    """One page of engine-written grant and tier rows of ``rule``, after the reversal cursor."""
    query = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind__in=(keys.GRANT_KIND, keys.TIER_KIND),
        status=keys.AWARDED, metadata__rule_id=rule.id, metadata__source__in=["auto", "backfill"],
    )
    if state.reversal_cursor_pk:
        query = query.filter(pk__gt=VolunteerSourceReceipt._meta.pk.to_python(state.reversal_cursor_pk))
    return list(query.order_by("pk").values(
        "pk", "actor_id", "kind", "metadata__badge_id", "metadata__threshold",
    )[:REVERSAL_PAGE])


def run_reversals(rule, *, now, tally):
    """Revoke held badges of a live, reversible rule whose condition no longer holds (4.3)."""
    state = state_for(rule, now)
    rows = _holders_page(rule, state)
    holders = []
    for row in rows:
        badge_id = row["metadata__badge_id"]
        entry = definition(badge_id)
        if not entry or not entry["reversible"] or badge_id not in rule.badge_ids:
            continue
        tier = row["metadata__threshold"] if row["kind"] == keys.TIER_KIND else None
        holders.append((row["actor_id"], badge_id, tier))
    error = False
    for reversal in rule.reversals(holders=holders) if holders else ():
        user = get_user_model()(pk=reversal.user_id)
        try:
            with transaction.atomic():
                if reversal.tier is None:
                    changed = revoke_badge(user, reversal.badge_id, reason_code=reversal.reason_code,
                                           only_sources=("auto", "backfill"))
                else:
                    changed = revoke_tier(user, reversal.badge_id, reversal.tier, reason_code=reversal.reason_code,
                                          only_sources=("auto", "backfill"))
            if changed:
                tally.counts["revoked"] += 1
        except Exception as exc:  # noqa: BLE001 - one bad row never stops the pass
            tally.row_errors[type(exc).__name__] += 1
            error = True
    if not error:
        state.reversal_cursor_pk = str(rows[-1]["pk"]) if len(rows) >= REVERSAL_PAGE else ""
        state.save(update_fields=["reversal_cursor_pk", "updated_at"])


def _reversible(rule):
    return any((definition(badge_id) or {}).get("reversible") for badge_id in rule.badge_ids)


def _merge(progress, tally):
    """Fold this tick's tallies into the day's progress (bounded: SECTION_CAP rows per badge)."""
    for name in ("counts", "ineligible", "row_errors", "state_counts"):
        merged = Counter(progress.get(name) or {})
        merged.update(getattr(tally, name))
        progress[name] = dict(sorted(merged.items()))
    progress["rule_errors"] = {**(progress.get("rule_errors") or {}), **tally.rule_errors}
    shadow = progress.get("shadow") or {}
    for badge_id, rows in tally.shadow.items():
        section = shadow.setdefault(badge_id, {"total": 0, "rows": []})
        known = {(row[0], row[1]) for row in section["rows"]}
        for row in rows:
            if (row[0], row[1]) in known:
                continue
            known.add((row[0], row[1]))
            section["total"] += 1
            if len(section["rows"]) < SECTION_CAP:
                section["rows"].append(row)
    progress["shadow"] = dict(sorted(shadow.items()))
    progress["shadow_rules"] = sorted(set(progress.get("shadow_rules") or ()) | tally.shadow_rules)
    progress["live_rules"] = sorted(set(progress.get("live_rules") or ()) | tally.live_rules)
    return progress


def _result(status, **fields):
    return {"status": status, **fields}


def run_badge_daily(now=None):
    """Scheduler runner for the daily badge job. Always returns a status dict; never raises."""
    if not daily_enabled():
        return _result("disabled")
    now = now or timezone.now()
    local = timezone.localtime(now, MELBOURNE)
    if local.time() < START:
        return _result("not_yet")
    try:
        if not cache.add(LOCK_KEY, 1, LOCK_SECONDS):
            return _result("busy")
    except Exception as exc:  # noqa: BLE001 - an unreachable store never fails the scheduler
        return _result("busy", reason="claim_unavailable", error_code=type(exc).__name__)
    try:
        return _run(now, local)
    except Exception as exc:  # noqa: BLE001 - the job reports, never raises into the scheduler
        logger.warning("badge_daily_failed error_type=%s", type(exc).__name__)
        return _result("partial", error_code=type(exc).__name__)
    finally:
        try:
            cache.delete(LOCK_KEY)
        except Exception:  # noqa: BLE001 - the lock expires on its own
            pass


def _run(now, local):
    from .digest import build_digest

    auto_grant = auto_grant_enabled()
    until = start_of_local_day(now)
    run, _ = BadgeDigestRun.objects.get_or_create(
        community=community_id(), local_date=local.date(),
        defaults=dict(mode="shadow", payload=empty_progress(), complete=False),
    )
    current = dict(run.payload or empty_progress())
    pending = current.get("scan_pending")
    waiting = set(current.get("shadow_waiting") or ())
    if pending is not None and waiting:
        # A slow collector can catch up after the staff digest was delivered.
        # Re-scan only those rules that now have a complete source frontier.
        resumed = {rule_id for rule_id in waiting if rule_id in REGISTRY and
                   REGISTRY[rule_id].shadow_source_status(until) == "ready"}
        pending = set(pending) | resumed
    if run.complete and not pending:
        return _result("already_ran")
    tally = _Tally()
    deadline = monotonic() + PASS_SECONDS
    rules = ordered_rules()
    for rule in rules:
        if pending is not None and rule.id not in pending:
            continue
        if monotonic() >= deadline:
            tally.pending.append(rule.id)
            continue
        try:
            if run_rule(rule, now=now, until=until, auto_grant=auto_grant, tally=tally):
                tally.pending.append(rule.id)
        except Exception as exc:  # noqa: BLE001 - one rule's fault never stops the others
            name = type(exc).__name__
            tally.rule_errors[rule.id] = name
            tally.pending.append(rule.id)
            logger.warning("badge_rule_failed rule=%s error_type=%s", rule.id, name)
            try:
                BadgeRuleState.objects.filter(community=community_id(), rule_id=rule.id).update(
                    last_error_code=name[:64], last_run_at=now, updated_at=now,
                )
            except Exception:  # noqa: BLE001
                pass
    for rule in rules:
        if rule.id not in tally.live_rules or not _reversible(rule):
            continue
        if monotonic() >= deadline:
            break
        try:
            run_reversals(rule, now=now, tally=tally)
        except Exception as exc:  # noqa: BLE001
            tally.rule_errors.setdefault(rule.id, type(exc).__name__)
    # This audit field survives rendering and later retries. Repeated ticks
    # on one local date can contribute exactly one version per rule.
    current["shadow_completed"] = {**(current.get("shadow_completed") or {}), **tally.shadow_completed}
    current["shadow_waiting"] = sorted((waiting - set(tally.shadow_completed) - tally.live_rules) | tally.shadow_waiting)
    if run.complete:
        # Keep the delivered report immutable. Newly written awards will be
        # included in the next report's write-time window.
        current["scan_pending"] = tally.pending
        BadgeDigestRun.objects.filter(pk=run.pk).update(payload=current, updated_at=timezone.now())
        return _result("partial" if tally.pending else "completed", digest="already_built",
                       counts=dict(tally.counts), row_errors=dict(tally.row_errors),
                       rule_errors=dict(tally.rule_errors), rules_pending=list(tally.pending))
    progress = _merge(current, tally)
    progress["scan_pending"] = tally.pending
    mode = "live" if progress["live_rules"] else "shadow"
    BadgeDigestRun.objects.filter(pk=run.pk).update(payload=progress, mode=mode, updated_at=timezone.now())
    built = False
    delivery = None
    if not tally.pending or local.time() >= BUILD_BY:
        # The window ends at the build time, after this tick's writes, so a grant
        # written by this morning's run is listed today, not tomorrow.
        report = build_digest(local.date(), now=max(now, timezone.now()), built_late=tally.pending)
        built = True
        prune_digest_runs(local.date())
        if delivery_enabled():
            delivery = _queue(report, now)
    fields = dict(
        mode=mode, rules=len(rules), digest="built" if built else "pending",
        counts=dict(tally.counts), ineligible=dict(tally.ineligible), row_errors=dict(tally.row_errors),
        rule_errors=dict(tally.rule_errors), rules_pending=list(tally.pending),
    )
    if auto_grant and not progress["live_rules"]:
        fields["reason"] = "no_rule_live"
    if delivery is not None:
        fields["delivery"] = delivery
        if delivery.get("reason"):
            # Nobody (or no owner) can receive the report: say so in the status too.
            fields["reason"] = delivery["reason"]
    partial = bool(tally.rule_errors or tally.row_errors or tally.pending or (delivery or {}).get("reason"))
    return _result("partial" if partial else "completed", **fields)


def prune_digest_runs(today):
    """Delete this community's report rows older than ``DIGEST_RETENTION_DAYS``. Returns the count."""
    cutoff = today - timedelta(days=DIGEST_RETENTION_DAYS)
    deleted, _ = BadgeDigestRun.objects.filter(community=community_id(), local_date__lt=cutoff).delete()
    return deleted


def _queue(report, now):
    """The delivery-row step (7.3). A fault here is reported; the delivery runner queues the rows later."""
    from .delivery import queue_deliveries

    try:
        summary = queue_deliveries(report, now)
    except Exception as exc:  # noqa: BLE001 - the report is built; queuing is retried by the runner
        logger.warning("badge_digest_queue_failed error_type=%s", type(exc).__name__)
        return {"reason": "queue_failed", "error_code": type(exc).__name__}
    return {key: summary.get(key) for key in ("recipients", "reachable", "no_slack_identity", "reason")}
