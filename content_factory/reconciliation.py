"""
Pull-based reconciliation between local ContentFactoryRun rows and content-factory.

The mlai↔content-factory seam is callback-driven: content-factory pushes
progress/terminal events from a durable outbox that retries for roughly two
hours (10 attempts, exponential backoff) and then parks the delivery in its
failed/ archive, never to be retried. If this backend is unreachable for
longer than that window, a run's terminal event is permanently lost and the
local run stays queued/running forever. The inverse ghost also exists: when
a dispatch response is lost, the local row is created under an invented
``vibe-marketing-*`` id for a run content-factory never accepted.

This sweep is the safety net for the pull direction:

- Local runs stuck in an active status past the stale threshold are probed
  via ``GET /api/runs/{run_id}`` and adopted (remote truth synced into the
  local snapshot) or, when content-factory has no record (404), failed
  honestly so they stop looking in-flight.
- ``vibe-marketing-*`` placeholder ids are failed without probing:
  content-factory never accepted the dispatch that would have minted a real
  id, and probing an unknown id is not free — content-factory's status read
  creates an empty artifact directory per unknown-id probe (the ghost-dir
  mechanism observed in production).
- Only workflows content-factory's durable status read actually covers are
  probed; for anything else a 404 proves nothing, so those runs are left to
  the callback spine.
- An article that content-factory took in and then turned down leaves only a
  receipt over there, so a start without a first report is asked about after
  a minute. Until the stale threshold only an end is adopted.

Remote runs with no local record are already materialized by the callback
handlers' ``update_or_create`` spine whenever any event arrives; this module
deliberately does not try to discover them (content-factory exposes no run
listing), it only closes the local-side gaps.

The scheduler loop ticks every minute; each candidate run carries a
``reconciled_at`` stamp so it is probed at most once per probe interval, and
each tick probes at most a small batch. A healthy system does one cheap
indexed query per tick and nothing else.
"""

import logging
from copy import deepcopy
from datetime import timedelta
from typing import Optional

import requests

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

from .run_status_contract import ACTIVE
from .nightly_refresh_reconciliation import admitted_nightly_refresh, nightly_refresh_candidates

logger = logging.getLogger(__name__)

# Runs in these statuses are owned by content-factory: progress arrives via
# callbacks, so one that stops updating is either still (slowly) working,
# lost its terminal callback, or never existed remotely at all.
ACTIVE_RUN_STATUSES = tuple(sorted(ACTIVE))

# Workflows admitted to the existing reconciliation population. CF also reads
# discovery from its workflow-independent artifact paths, but admitting it
# requires an explicit creation-time boundary to avoid replaying old history.
# Keep other workflows out until their status/recovery contracts are verified.
DURABLY_READABLE_WORKFLOWS = frozenset(
    {
        "direct_generate",
        "confirmed_topic",
        "article_generation",
    }
)

# Local run ids invented when a dispatch to content-factory failed or its
# response was lost (see _create_local_run in vibe_marketing_views). By
# construction content-factory never accepted these, so they are failed
# locally without a probe.
PLACEHOLDER_RUN_ID_PREFIX = "vibe-marketing-"

PLACEHOLDER_FAILURE_ERROR = (
    "content-factory never confirmed this dispatch (local placeholder run id); "
    "closed by the reconciliation sweep. Re-trigger the operation if it is still needed."
)
MISSING_REMOTE_FAILURE_ERROR = (
    "content-factory has no record of this run; its dispatch or run state was lost. "
    "Closed by the reconciliation sweep so it no longer appears in-flight. "
    "Re-trigger the operation if it is still needed."
)


def _setting_int(name: str, default: int) -> int:
    try:
        value = int(getattr(settings, name, default) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _stale_after() -> timedelta:
    return timedelta(minutes=_setting_int("CONTENT_FACTORY_RECONCILIATION_STALE_MINUTES", 10))


def _probe_interval() -> timedelta:
    return timedelta(minutes=_setting_int("CONTENT_FACTORY_RECONCILIATION_PROBE_INTERVAL_MINUTES", 2))


# A start that the worker took in reports within seconds. One that it turned down says so only when it is asked.
START_REPORTS_WITHIN = timedelta(minutes=1)


def _batch_limit() -> int:
    return _setting_int("CONTENT_FACTORY_RECONCILIATION_BATCH_LIMIT", 10)


def discovery_reconciliation_since(value):
    """Parse an explicit aware admission boundary; absent/invalid disables it."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = parse_datetime(value.strip())
    except ValueError:
        return None
    return parsed if parsed is not None and timezone.is_aware(parsed) else None


def _stale_run_candidates(now):
    from .run_state import ARTICLE_WORKFLOWS
    not_begun = Q(workflow__in=ARTICLE_WORKFLOWS, status=ContentFactoryRunStatus.QUEUED, current_step="queued",
                  updated_at__lt=now - START_REPORTS_WITHIN) & ~Q(run_id__startswith=PLACEHOLDER_RUN_ID_PREFIX)
    return ContentFactoryRun.objects.filter(
        Q(updated_at__lt=now - _stale_after()) | not_begun, status__in=ACTIVE_RUN_STATUSES,
    ).filter(
        Q(reconciled_at__isnull=True) | Q(reconciled_at__lt=now - _probe_interval())
    ).order_by("updated_at", "pk")


def preview_discovery_reconciliation(*, created_since, limit=10, now=None):
    """Count a bounded discovery cohort without providers, repairs or writes.

    This previews candidate selection only. Remote status and eventual actions
    remain unknown. The broader reconciliation sweep is never called here.
    """
    since = discovery_reconciliation_since(created_since)
    if since is None or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("An aware ISO creation boundary and a limit from 1 to 100 are required.")
    candidates = _stale_run_candidates(now or timezone.now()).filter(
        workflow="auto_discovery", created_at__gte=since,
    )
    selected = list(candidates.values_list("status", flat=True)[:limit])
    return {
        "mode": "read_only_candidate_preview",
        "created_since": since.isoformat(),
        "limit": limit,
        "eligible": candidates.count(),
        "selected": len(selected),
        "selected_by_status": {status: selected.count(status) for status in sorted(set(selected))},
        "remote_actions": "not_probed",
    }


def _remote_base_url() -> str:
    base_url = str(getattr(settings, "CONTENT_FACTORY_URL", "") or "").strip()
    if base_url:
        return base_url.rstrip("/")
    if getattr(settings, "IS_LOCAL_ENV", False):
        return "http://localhost:8001"
    return ""


def _remote_headers() -> dict:
    headers = {"Content-Type": "application/json"}
    api_key = getattr(settings, "CONTENT_FACTORY_API_KEY", None)
    if api_key:
        headers["X-API-KEY"] = api_key
    return headers


def _stamp_reconciled(run_id: str, now) -> None:
    # .update() skips auto_now, so the probe stamp does not disturb the
    # updated_at staleness signal the sweep itself keys on.
    ContentFactoryRun.objects.filter(run_id=run_id).update(reconciled_at=now)


def _ended(response) -> bool:
    """Whether the worker says that this run is over."""
    from workflow_runs.status import normalize_run_status
    try:
        payload = response.json() if response.status_code == 200 else None
    except ValueError:
        return False
    return (isinstance(payload, dict) and bool(payload.get("status"))
            and normalize_run_status(payload["status"]) not in ACTIVE_RUN_STATUSES)


def _finalize_run_failure(run_id: str, *, error: str, outcome: str, now) -> bool:
    """
    Fail a stuck run, re-checking under lock that it is still active.

    A callback can land between candidate selection and this write; the
    status re-check makes the sweep lose that race instead of downgrading a
    freshly-updated run.
    """
    from organizations.models import Organization
    original = ContentFactoryRun.objects.filter(run_id=run_id).values("organization_id", "run_request").first()
    if original is None:
        return False
    with transaction.atomic():
        if original["organization_id"] is not None:
            organization = Organization.objects.select_for_update().filter(pk=original["organization_id"]).first()
            if organization is None:
                return False
        run = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first()
        if run is None or run.status not in ACTIVE_RUN_STATUSES or run.organization_id != original["organization_id"]:
            return False
        nightly_refresh = run.workflow == "island_refresh"
        if nightly_refresh and (not admitted_nightly_refresh(run) or run.run_request != original["run_request"]):
            return False
        result = dict(run.result or {})
        result["reconciliation"] = {"outcome": outcome, "checked_at": now.isoformat()}
        result["reconciliation_refund_pending"] = not nightly_refresh
        run.status = ContentFactoryRunStatus.FAILED
        run.error = error
        run.resume_available = False
        run.reconciled_at = now
        run.result = result
        run.save(
            update_fields=[
                "status",
                "error",
                "resume_available",
                "reconciled_at",
                "result",
                "updated_at",
            ]
        )
    if nightly_refresh:
        return True
    try:
        _refund_failed_run(run, reason=outcome)
    except Exception:
        logger.warning("content_factory_reconciliation_refund_pending run_id=%s", run.run_id)
    return True


def _adopt_remote_payload(run: ContentFactoryRun, payload: dict) -> str:
    """
    Sync the remote run snapshot into the local row; returns the normalized
    status the run now carries.
    """
    from content_factory.service_views import _sync_content_factory_run_snapshot
    from workflow_runs.status import normalize_run_status

    normalized_status = normalize_run_status(payload.get("status"))
    sync_payload = dict(payload)
    sync_payload["workflow"] = str(payload.get("workflow") or run.workflow)
    sync_payload["status"] = normalized_status
    step_states = payload.get("step_states") or payload.get("steps") or {}
    if not isinstance(step_states, dict):
        step_states = {}
    if run.workflow in {"auto_discovery", "island_refresh"}:
        # Status polling does not return the admitted request or identity.
        # Preserve those from the current row, not the pre-network snapshot,
        # and let a callback/cancellation that already finished it win.
        with transaction.atomic():
            current = ContentFactoryRun.objects.select_for_update().filter(pk=run.pk).first()
            if current is None:
                return run.status
            if current.workflow != run.workflow or current.status not in ACTIVE_RUN_STATUSES:
                return current.status
            if current.workflow == "island_refresh" and not admitted_nightly_refresh(current):
                raise ValueError("Nightly refresh has no admitted saved recovery scope.")
            if sync_payload["workflow"] != current.workflow:
                raise ValueError("Research status belongs to another workflow.")
            for key in ("run_id", "job_id", "task_id"):
                if payload.get(key) not in (None, "", current.run_id):
                    raise ValueError("Research status belongs to another execution.")
            remote_request = payload.get("run_request")
            for key in ("domain", "github_repo", "slack_user_id"):
                saved = getattr(current, key) or ""
                for observation in (payload, remote_request if isinstance(remote_request, dict) else {}):
                    observed = observation.get(key)
                    if observed not in (None, "") and observed != saved:
                        raise ValueError("Research status changes the saved identity.")
                sync_payload[key] = saved
            sync_payload["run_request"] = deepcopy(current.run_request or {})
            observed, _ = _sync_content_factory_run_snapshot(
                run_id=current.run_id, data=sync_payload, step_states=step_states,
            )
            return observed.status
    # The answer of the writer leaves out whose run it is. That stays as it was saved.
    for key in ("domain", "github_repo", "slack_user_id"):
        sync_payload[key] = sync_payload.get(key) or getattr(run, key) or ""
    _sync_content_factory_run_snapshot(run_id=run.run_id, data=sync_payload, step_states=step_states)
    return normalized_status


def run_content_factory_reconciliation_sweep(*, limit: Optional[int] = None, now=None) -> dict:
    """
    One reconciliation pass. Idempotent and self-throttling, safe to tick
    every scheduler loop.
    """
    now = now or timezone.now()
    limit = limit if isinstance(limit, int) and limit > 0 else _batch_limit()
    covered = Q(run_id__startswith=PLACEHOLDER_RUN_ID_PREFIX) | Q(workflow__in=DURABLY_READABLE_WORKFLOWS)
    discovery_since = discovery_reconciliation_since(
        getattr(settings, "CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE", ""),
    )
    if discovery_since is not None:
        covered |= Q(workflow="auto_discovery", created_at__gte=discovery_since)
    nightly_since = discovery_reconciliation_since(
        getattr(settings, "CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE", ""),
    )
    if nightly_since is not None:
        covered |= nightly_refresh_candidates(nightly_since)
    candidates = list(_stale_run_candidates(now).filter(covered)[:limit])

    summary = {
        "status": "completed",
        "checked": 0,
        "failed_placeholder": 0,
        "adopted": 0,
        "remote_active": 0,
        "failed_missing": 0,
        "errors": 0,
        "recovery_requested": 0,
        "cancelled_stalled": 0,
    }
    summary["settled_stopped_articles"] = _settle_stopped_article_runs(limit=limit, now=now)
    _settle_sweep_refunds(limit=limit)
    if not candidates:
        return summary

    base_url = _remote_base_url()
    headers = _remote_headers()
    recovery_supported = None

    for run in candidates:
        if run.workflow == "island_refresh" and not admitted_nightly_refresh(run):
            continue
        from .dispatch_binding import run_is_dispatch_token_keyed
        # A start that hasn't begun is asked about early. Then only an end counts: one that waits for its turn has time.
        early = run.updated_at >= now - _stale_after()
        if early and run_is_dispatch_token_keyed(run):
            continue
        summary["checked"] += 1

        if run_is_dispatch_token_keyed(run):
            from .dispatch_models import ContentFactoryDispatchOutbox
            if ContentFactoryDispatchOutbox.objects.filter(client_request_id=run.run_id,
                    state__in=["pending", "delivering", "refund_pending", "awaiting_resolution"]).exists():
                continue

        if run.run_id.startswith(PLACEHOLDER_RUN_ID_PREFIX):
            from .dispatch_models import ContentFactoryDispatchOutbox
            if ContentFactoryDispatchOutbox.objects.filter(client_request_id=run.run_request.get("client_request_id", run.run_id),
                    state__in=["pending", "delivering", "refund_pending", "awaiting_resolution"]).exists():
                continue
            if _finalize_run_failure(
                run.run_id,
                error=PLACEHOLDER_FAILURE_ERROR,
                outcome="placeholder_never_dispatched",
                now=now,
            ):
                summary["failed_placeholder"] += 1
                logger.warning(
                    "Reconciliation closed placeholder run %s (workflow=%s, domain=%s): "
                    "dispatch was never confirmed by content-factory",
                    run.run_id,
                    run.workflow,
                    run.domain,
                )
            continue

        if not base_url:
            # Without a configured remote there is nothing to probe; leave
            # real-id runs untouched rather than guessing. Stamp the probe so
            # the warning repeats once per probe interval, not every tick.
            summary["errors"] += 1
            _stamp_reconciled(run.run_id, now)
            logger.warning(
                "Reconciliation cannot probe run %s: CONTENT_FACTORY_URL is not configured",
                run.run_id,
            )
            continue

        try:
            response = requests.get(
                f"{base_url}/api/runs/{run.run_id}",
                headers=headers,
                timeout=(3, 30),
            )
        except requests.RequestException as exc:
            summary["errors"] += 1
            _stamp_reconciled(run.run_id, now)
            logger.warning(
                "Reconciliation probe for run %s failed: %s", run.run_id, exc
            )
            continue

        if early and not _ended(response):
            summary["remote_active"] += 1
            _stamp_reconciled(run.run_id, now)
            continue

        if response.status_code == 200:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if not isinstance(payload, dict) or not payload.get("status"):
                summary["errors"] += 1
                _stamp_reconciled(run.run_id, now)
                logger.warning(
                    "Reconciliation probe for run %s returned an unusable payload",
                    run.run_id,
                )
                continue
            try:
                from workflow_runs.status import normalize_run_status
                remote_status = normalize_run_status(payload.get("status"))
                # CF's lease-aware orphan sweeper owns research worker recovery.
                # CF's /recover endpoint currently supports article orchestration
                # only; do not start its cancel/refund ladder for research.
                if (
                    run.workflow not in {"auto_discovery", "island_refresh"}
                    and remote_status in ACTIVE_RUN_STATUSES
                    and remote_heartbeat_stale(payload, now=now)
                ):
                    if recovery_supported is None:
                        recovery_supported = worker_recovery_supported(base_url=base_url, headers=headers)
                    if not recovery_supported:
                        summary["remote_active"] += 1
                        _stamp_reconciled(run.run_id, now)
                        continue
                    outcome = recover_stalled_run(run, base_url=base_url, headers=headers, now=now)
                    if outcome == "cancelled_stalled":
                        # Nobody writes about its topic now, so it can be picked again.
                        from .vibe_marketing_views import _release_cancelled_article_keyword
                        _release_cancelled_article_keyword(run.organization, run)
                    if outcome == "recovery_requested":
                        summary["recovery_requested"] += 1
                    elif outcome == "cancelled_stalled":
                        summary["cancelled_stalled"] += 1
                    else:
                        summary["remote_active"] += 1
                    _stamp_reconciled(run.run_id, now)
                    continue
                normalized = _adopt_remote_payload(run, payload)
            except Exception:
                summary["errors"] += 1
                _stamp_reconciled(run.run_id, now)
                logger.exception("Reconciliation failed to adopt remote state for run %s", run.run_id)
                continue
            _stamp_reconciled(run.run_id, now)
            if normalized in ACTIVE_RUN_STATUSES:
                summary["remote_active"] += 1
            else:
                summary["adopted"] += 1
                logger.info(
                    "Reconciliation adopted remote state for run %s: %s -> %s",
                    run.run_id,
                    run.status,
                    normalized,
                )
        elif response.status_code == 404:
            if _finalize_run_failure(
                run.run_id,
                error=MISSING_REMOTE_FAILURE_ERROR,
                outcome="missing_on_remote",
                now=now,
            ):
                summary["failed_missing"] += 1
                logger.warning(
                    "Reconciliation closed run %s (workflow=%s, domain=%s): "
                    "content-factory returned 404",
                    run.run_id,
                    run.workflow,
                    run.domain,
                )
        else:
            summary["errors"] += 1
            _stamp_reconciled(run.run_id, now)
            logger.warning(
                "Reconciliation probe for run %s returned HTTP %s; leaving run untouched",
                run.run_id,
                response.status_code,
            )

    return summary


def _version_tuple(value):
    try:
        return tuple(int(part) for part in str(value).split("-", 1)[0].split("."))
    except ValueError:
        return ()


def worker_recovery_supported(*, base_url, headers):
    """Enable the recovery/failure ladder only after confirmed endpoint support."""
    try:
        response = requests.get(f"{base_url}/health", headers=headers, timeout=(3, 10))
        body = response.json() if response.status_code == 200 else {}
        runtime = body.get("runtime") if isinstance(body, dict) else {}
        version = runtime.get("version") if isinstance(runtime, dict) else None
        return bool(_version_tuple(version) >= (2, 1, 0))
    except (requests.RequestException, ValueError, AttributeError):
        return False


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = parse_datetime(value)
        return timezone.make_aware(stamp) if stamp and timezone.is_naive(stamp) else stamp
    except (TypeError, ValueError, OverflowError):
        return None


def remote_heartbeat_stale(payload, *, now):
    """Use execution heartbeat/progress, never the timestamp of the GET itself."""
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    values = [payload.get(key) or result.get(key) for key in ("activity_heartbeat_at", "last_progress_at", "heartbeat_at")]
    stamps = [stamp for value in values if (stamp := _timestamp(value))]
    if stamps:
        return max(stamps) < now - timedelta(minutes=10)
    # A fresh lease is explicitly reported as active even by workers that do
    # not expose the timestamp yet. Missing heartbeat otherwise needs recovery.
    return payload.get("run_activity_state") not in {"active", "recovering"}


def recovery_was_accepted(payload):
    """A successful HTTP response is insufficient proof of requeued execution."""
    return isinstance(payload, dict) and any(payload.get(key) is True for key in (
        "recovery_requested", "stale_recovery_requeued", "orphaned_recovery_requeued"))


def _claim_run_recovery(run, now):
    with transaction.atomic():
        current = ContentFactoryRun.objects.select_for_update().filter(run_id=run.run_id, status__in=ACTIVE_RUN_STATUSES).first()
        if not current or (current.result or {}).get("reconciliation_recovery"):
            return False
        result = {**(current.result or {}), "reconciliation_recovery": {"requested_at": now.isoformat(), "accepted": False}}
        ContentFactoryRun.objects.filter(pk=current.pk, status__in=ACTIVE_RUN_STATUSES).update(result=result, reconciled_at=now)
        return True


def _record_recovery_result(run_id, *, accepted, now):
    with transaction.atomic():
        current = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id, status__in=ACTIVE_RUN_STATUSES).first()
        if current:
            result = dict(current.result or {})
            result["reconciliation_recovery"] = {**result.get("reconciliation_recovery", {}),
                "accepted": accepted, "checked_at": now.isoformat()}
            ContentFactoryRun.objects.filter(pk=current.pk).update(result=result)


def recover_stalled_run(run, *, base_url, headers, now):
    """Ask the worker once; after five minutes without progress, fence and refund."""
    previous = (run.result or {}).get("reconciliation_recovery") or {}
    requested_at = _timestamp(previous.get("requested_at"))
    if previous:
        if requested_at and now - requested_at < timedelta(minutes=5):
            return "waiting_for_recovery"
        return _stop_stalled_article(run, base_url=base_url, headers=headers, now=now)
    if not _claim_run_recovery(run, now):
        return "waiting_for_recovery"
    accepted = False
    try:
        response = requests.post(f"{base_url}/api/runs/{run.run_id}/recover", headers=headers,
            json={"reason": "worker_heartbeat_lost"}, timeout=(3, 30))
        accepted = response.status_code in {200, 202} and recovery_was_accepted(response.json())
    except (requests.RequestException, ValueError):
        pass
    _record_recovery_result(run.run_id, accepted=accepted, now=now)
    return "recovery_requested" if accepted else "recovery_unconfirmed"


def _stop_stalled_article(run, *, base_url, headers, now):
    """A recovery deadline requests a stop; it never proves that a write failed."""
    from .article_publication_evidence import cancellation_receipt
    from .article_publication_evidence import expected_article_cancellation
    from .service_views import _apply_cancellation_receipt
    from .run_cancellation import cancellation_request_fields
    # A lost worker heartbeat is a system stop, never the owner's (IF-20).
    reasons = cancellation_request_fields("worker_heartbeat_lost", "system")
    original_result = deepcopy(run.result)
    result = dict(original_result or {})
    attempts = result.get("article_stop_attempts", 0)
    if type(attempts) is not int or attempts >= 3:
        return "recovery_unconfirmed"
    claimed_result = {**result, "article_stop_attempts": attempts + 1}
    # Sweeps can hold the same stale snapshot. Claim against its result as well
    # as its heartbeat, without making our own HTTP attempt look like progress.
    claimed = ContentFactoryRun.objects.filter(pk=run.pk, status=run.status,
        updated_at=run.updated_at, result=original_result).update(result=claimed_result)
    if not claimed:
        return "callback_won"
    try:
        response = requests.post(f"{base_url}/api/runs/{run.run_id}/cancel", headers=headers,
            json={"reason": "worker_heartbeat_lost", **reasons,
                "expected_cancellation_v1": expected_article_cancellation(run)}, timeout=(3, 15))
        remote = response.json() if response.status_code in {200, 202} else {}
        if cancellation_receipt(run, remote) is not None:
            # An older worker does not echo the reason; ours still labels the stop.
            incoming = {**reasons, **dict(remote.get("result") or {})}
            for key in ("article_cancellation_v1", "publication_evidence_v1"):
                if key in remote:
                    incoming[key] = remote[key]
            receipt = _apply_cancellation_receipt(run.run_id, {"domain": run.domain, "status": "cancelled", "result": incoming})
            if receipt.status_code == 200:
                return "cancelled_stalled"
    except Exception:
        logger.warning("article_stall_stop_unconfirmed run_id=%s", run.run_id)
    if attempts == 2:
        finalized = ContentFactoryRun.objects.filter(pk=run.pk, status=run.status,
            updated_at=run.updated_at, result=claimed_result).update(
            status="blocked", resume_available=False,
            error="Worker cancellation could not be verified. Publication and payment need reconciliation.",
            result={**claimed_result, "article_settlement_status": "needs_reconciliation"})
        if not finalized:
            return "callback_won"
    return "recovery_unconfirmed"


def _refund_failed_run(run, *, reason):
    from .billing_lineage import ARTICLE_CHARGE_PREFIX, original_article_spend_for_run, paid_article_request
    from .article_publication_evidence import refund_reconciliation_reason
    from integrations.services.article_generation import refund_content_factory_request_for_user
    # Credit is local ledger I/O. Keep the run lock through the idempotent credit
    # so a later callback cannot replace the checked evidence midway through it.
    with transaction.atomic():
        from organizations.models import Organization
        if getattr(run, "organization_id", None):
            Organization.objects.select_for_update().filter(pk=run.organization_id).first()
        current = ContentFactoryRun.objects.select_for_update().filter(pk=run.pk).first()
        if current is None:
            return
        result = dict(current.result or {})
        terminal_receipt = result.get("article_terminal_refund")
        receipt = dict(terminal_receipt) if isinstance(terminal_receipt, dict) else {}
        if receipt.get("status") in {"refunded", "not_required"}:
            return
        stop_reason = refund_reconciliation_reason(current)
        if stop_reason:
            if stop_reason == "stop_required" and receipt.get("status") == "needs_reconciliation":
                stop_reason = "needs_reconciliation"
            current.result = {**result, "article_terminal_refund": {**receipt, "status": stop_reason},
                "reconciliation_refund_pending": True}
            current.save(update_fields=["result"])
            return
        request = current.run_request or {}
        from .first_article_entitlement import entitled_request, release_entitlement
        if entitled_request(request):
            # A free first article has no spend to credit. Its stop releases the
            # attempt once, unless another run of its lineage delivered or is going.
            released = release_entitlement(organization=current.organization_id, run=current, reason=reason)
            current.result = {**result, "reconciliation_refund_pending": False, "article_terminal_refund": {
                **receipt, "status": "not_required",
                "entitlement_released": released or receipt.get("entitlement_released") is True}}
            current.save(update_fields=["result"])
            return None
        paid_obligation = receipt.get("paid_obligation") is True or receipt.get("billing_resolution_required") is True
        ledger = original_article_spend_for_run(current)
        refund = None
        if ledger and ledger.user:
            request = {**request, "client_request_id": ledger.idempotency_key.removeprefix(ARTICLE_CHARGE_PREFIX)}
            refund = refund_content_factory_request_for_user(user=ledger.user, actor_id=ledger.created_by_slack_id or "",
                article_request=request, resolved_domain=current.domain, reason=reason)
            if refund is None:
                raise ValueError("The recorded spend's refund could not be verified.")
        elif paid_article_request(request) or paid_obligation:
            raise ValueError("The recorded spend could not be resolved for refund.")
        if receipt:
            result["article_terminal_refund"] = {**receipt, "status": "refunded" if refund else "not_required"}
            if refund:
                result["article_terminal_refund"]["refund_ledger_id"] = str(refund.pk)
        current.result = {**result, "reconciliation_refund_pending": False}
        current.save(update_fields=["result"])
        return refund


def _settle_stopped_article_runs(*, limit, now):
    """Ask the worker to prove that a stopped article stopped; elapsed time never proves no effects."""
    from .article_publication_evidence import cancellation_receipt, expected_article_cancellation
    from .run_state import ARTICLE_WORKFLOWS
    from .vibe_marketing_views import _call_content_factory_run_action
    from .service_views import _apply_cancellation_receipt
    from .run_cancellation import cancellation_request_fields
    # Settling a no-value run is a system stop (IF-20).
    reasons = cancellation_request_fields("system_stop", "system")
    count = 0
    candidates = ContentFactoryRun.objects.filter(status="cancelled", workflow__in=ARTICLE_WORKFLOWS,
        result__reconciliation_refund_pending=True, result__article_terminal_refund__status="stop_required",
        updated_at__lt=now - _stale_after()).filter(
        Q(reconciled_at__isnull=True) | Q(reconciled_at__lt=now - _probe_interval())).order_by("updated_at")[:limit]
    for run in candidates:
        original_result = deepcopy(run.result)
        result = dict(original_result or {})
        attempts = result.get("article_settlement_attempts", 0)
        if type(attempts) is not int or attempts >= 3:
            continue
        claimed_result = {**result, "article_settlement_attempts": attempts + 1,
            "article_settlement_status": "needs_reconciliation" if attempts == 2 else "stop_pending"}
        if attempts == 2:
            claimed_result["article_terminal_refund"] = {**dict(result.get("article_terminal_refund") or {}),
                "status": "needs_reconciliation"}
        # Claim before remote I/O. Preserve evidence-only writes as well as
        # preventing duplicate sweeps from spending the same attempt.
        claimed = ContentFactoryRun.objects.filter(pk=run.pk, status=run.status, updated_at=run.updated_at,
            reconciled_at=run.reconciled_at, result=original_result).update(reconciled_at=now, result=claimed_result)
        if not claimed:
            continue
        try:
            remote = _call_content_factory_run_action(run_id=run.run_id, action="cancel", workflow=run.workflow,
                payload={"reason": "article_terminal_no_value", **reasons,
                    "expected_cancellation_v1": expected_article_cancellation(run)}, transport_errors_are_pending=True)
            if cancellation_receipt(run, remote) is None:
                continue
            incoming = {**reasons, **dict(remote.get("result") or {})}
            for key in ("article_cancellation_v1", "publication_evidence_v1"):
                if key in remote:
                    incoming[key] = remote[key]
            response = _apply_cancellation_receipt(run.run_id, {"domain": run.domain, "status": "cancelled",
                "result": incoming})
            if response.status_code == 200:
                count += 1
        except Exception:
            # Keep the claimed attempt durable and continue the batch. Never log
            # provider bodies or turn unavailable evidence into a credit.
            logger.warning("article_settlement_pending run_id=%s", run.run_id)
    return count


def _settle_sweep_refunds(*, limit):
    from .article_publication_evidence import TERMINAL_REFUND_STATUSES
    for run in ContentFactoryRun.objects.filter(status__in=sorted(TERMINAL_REFUND_STATUSES), result__reconciliation_refund_pending=True).filter(
            Q(result__article_terminal_refund__status__isnull=True) |
            ~Q(result__article_terminal_refund__status__in=["needs_reconciliation", "deferred_to_goal"]))[:limit]:
        try:
            # What was recorded about a stop decides on its points. Without it, only the order is known to have gone nowhere.
            if (run.run_request or {}).get("pending_billing_refund") and "article_terminal_refund" not in (run.result or {}):
                from .vibe_marketing_views import _process_pending_dispatch_refund
                _process_pending_dispatch_refund(run)
            else:
                _refund_failed_run(run, reason="run_reconciliation_failed")
        except Exception:
            logger.warning("content_factory_reconciliation_refund_pending run_id=%s", run.run_id)
