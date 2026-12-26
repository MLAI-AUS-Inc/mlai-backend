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
import re
from copy import deepcopy
from datetime import timedelta
from typing import Optional

import requests

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

from .run_status_contract import ACTIVE, EXTERNAL_LABELS, PLATFORM_EXTENSIONS, RUN_STATUSES
from .nightly_refresh_reconciliation import admitted_nightly_refresh, nightly_refresh_candidates
from .run_reconciliation import authoritative_run, legacy_event_rows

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
        "repo_scan",
        "article_system_setup",
        "direct_generate",
        "confirmed_topic",
        "article_revision",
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


def _legacy_delivery_rows(json_field):
    """Keep absent JSON paths: SQL NOT-equality alone also excludes NULL paths."""
    setup = f"{json_field}__setup_delivery_v1__schema_version"
    article = f"{json_field}__article_delivery_v1__schema_version"
    rows = (Q(**{setup + "__isnull": True}) | ~Q(**{setup: 1})) & (
        Q(**{article + "__isnull": True}) | ~Q(**{article: 1}))
    # The admitted event owner has its own all-workflow pull path. This
    # legacy selector must never re-adopt a mutable status snapshot for it.
    return rows & legacy_event_rows() if json_field == "run_request" else rows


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
    ).filter(_legacy_delivery_rows("run_request")).order_by("updated_at", "pk")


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
    ContentFactoryRun.objects.filter(run_id=run_id).filter(legacy_event_rows()).update(reconciled_at=now)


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
    from .website_models import WebsiteConnection, WebsiteConnectionOperation
    from .website_contract import connection_contract, WebsiteAuthorityError
    original = ContentFactoryRun.objects.filter(run_id=run_id).values("organization_id", "run_request").first()
    if original is None:
        return False
    request = original["run_request"] or {}
    try:
        binding = connection_contract(request)
    except WebsiteAuthorityError:
        return False
    operation = None
    with transaction.atomic():
        # Use lifecycle order. Taking the run first would deadlock against a
        # disconnect holding the operation while cancelling that same run.
        if original["organization_id"] is not None:
            organization = Organization.objects.select_for_update().filter(pk=original["organization_id"]).first()
            if organization is None:
                return False
        if binding:
            website = WebsiteConnection.objects.select_for_update().filter(pk=binding["website_connection_id"],
                organization_id=original["organization_id"]).first()
            if website is None or website.generation != binding["connection_generation"] or website.state != "connected":
                return False
            if binding.get("repository_id") is not None and binding["repository_id"] != website.repository_id:
                return False
            if request.get("operation_id"):
                operation = WebsiteConnectionOperation.objects.select_for_update().filter(pk=request["operation_id"],
                    connection=website, generation=website.generation, action="workflow").first()
                if operation is None or operation.state in {"cancelled", "deleted", "denied", "completed"}:
                    return False
                if request.get("operation_attempt") != operation.payload.get("attempt", 1):
                    return False
        run = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first()
        if run is None or authoritative_run(run) or run.status not in ACTIVE_RUN_STATUSES or run.organization_id != original["organization_id"]:
            return False
        nightly_refresh = run.workflow == "island_refresh"
        if nightly_refresh and (not admitted_nightly_refresh(run) or run.run_request != request):
            return False
        try:
            current_binding = connection_contract(run.run_request or {})
        except WebsiteAuthorityError:
            return False
        if current_binding != binding or any((run.run_request or {}).get(key) != request.get(key)
                for key in ("operation_id", "operation_attempt", "deletion_epoch", "domain", "github_repo")):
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
        if operation is not None:
            operation.state = "cancelled"
            operation.receipt = {**(operation.receipt or {}), "status": "failed", "reason_code": outcome, "run_id": run.run_id}
            operation.save(update_fields=["state", "receipt", "updated_at"])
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
    if authoritative_run(run):
        return run.status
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
            if current is None or authoritative_run(current):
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
    from .website_connections import authority_guard, needs_repository_authority, scoped_run_contract
    from .website_contract import WebsiteAuthorityError, connection_contract
    from .portable_drafts import portable_run_update_allowed
    if needs_repository_authority({"workflow": run.workflow}) and not portable_run_update_allowed(run, sync_payload):
        try:
            original = scoped_run_contract(run)
            with authority_guard(original, action="read"):
                binding = connection_contract(original)
                # Worker status responses omit these model columns. Retain
                # the original authorized identity, including recovery after
                # an older sparse projection cleared the denormalized column.
                for key in ("domain", "github_repo"):
                    saved = str(original.get(key) or getattr(run, key, "") or "")
                    remote_request = sync_payload.get("run_request")
                    for observation in (sync_payload, remote_request if isinstance(remote_request, dict) else {}):
                        observed = str(observation.get(key) or "")
                        if observed and observed.casefold() != saved.casefold():
                            raise WebsiteAuthorityError("website_scope_mismatch", "The worker snapshot does not match the saved website identity.")
                    sync_payload[key] = saved
                if not sync_payload.get("slack_user_id"):
                    sync_payload["slack_user_id"] = original.get("slack_user_id") or run.slack_user_id
                sync_payload.update(binding)
                sync_payload["run_request"] = {**(run.run_request or {}), **(sync_payload.get("run_request") or {}), **binding}
                observed, _ = _sync_content_factory_run_snapshot(run_id=run.run_id, data=sync_payload, step_states=step_states)
                from .website_operations import observe_workflow_status
                observe_workflow_status(observed, sync_payload)
        except WebsiteAuthorityError as denied:
            # Consent may have been revoked after candidate selection. The
            # persisted cancellation wins over both this stale Python object
            # and any observation fallback for the worker's late snapshot.
            try:
                run.refresh_from_db()
            except ContentFactoryRun.DoesNotExist:
                return ContentFactoryRunStatus.CANCELLED
            if run.status in {"cancelled", "denied"} or denied.code in {
                    "website_scope_mismatch", "run_cancelled", "website_operation_cancelled",
                    "website_data_deleted", "website_connection_deleted"}:
                return run.status
            from .run_observations import proven_run, observation_payload
            from .service_views import _apply_run_snapshot
            sync_payload.setdefault("domain", run.domain)
            if proven_run(run.run_id, sync_payload) is None:
                return run.status
            safe = observation_payload(sync_payload, run)
            safe["result"] = {**safe.get("result", {}), "authority_denied": {"code": denied.code, "message": str(denied)}}
            response = _apply_run_snapshot(run.run_id, safe)
            if response.status_code >= 400:
                return run.status
            run.refresh_from_db()
            return run.status
    else:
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
        "failed_stalled": 0,
        "cancelled_stalled": 0,
    }
    from .setup_delivery_reconciliation import run_setup_delivery_reconciliation_sweep
    summary.update(run_setup_delivery_reconciliation_sweep(limit=limit, now=now))
    summary.update(_reconcile_orphan_operations(limit=limit, now=now))
    summary["settled_restart_receipts"] = _reconcile_restart_receipts(limit=limit, now=now)
    summary["redriven"] = _redrive_fixed_runs(limit=limit, now=now)
    summary["refusal_alerts"] = report_repeated_refusals(limit=limit, now=now)
    summary["queued_denied_refunds"] = _queue_denied_article_refunds(limit=limit, now=now)
    summary["queued_dispatch_rejected_refunds"] = _queue_dispatch_rejected_article_refunds(limit=limit, now=now)
    summary["queued_unrecoverable_refunds"] = _queue_unrecoverable_article_refunds(limit=limit, now=now)
    summary["settled_exhausted_articles"] = _settle_exhausted_article_runs(limit=limit, now=now)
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
                    elif outcome == "failed_stalled":
                        summary["failed_stalled"] += 1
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


REDRIVE_AFTER = {
    "website_run_changed": "2.1.0",
    "website_configuration_changed": "2.1.0",
    "article_system_setup_existing_unverified": "2.1.0",
}


def _version_tuple(value):
    try:
        return tuple(int(part) for part in str(value).split("-", 1)[0].split("."))
    except ValueError:
        return ()


def fixed_failure_can_redrive(code, version):
    """Only a named fixed failure and a confirmed sufficiently new worker qualify."""
    minimum = {**REDRIVE_AFTER, **getattr(settings, "CONTENT_FACTORY_REDRIVE_AFTER", {})}.get(code)
    return bool(minimum and _version_tuple(version) and _version_tuple(version) >= _version_tuple(minimum))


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
        if not current or authoritative_run(current) or (current.result or {}).get("reconciliation_recovery"):
            return False
        result = {**(current.result or {}), "reconciliation_recovery": {"requested_at": now.isoformat(), "accepted": False}}
        ContentFactoryRun.objects.filter(pk=current.pk, status__in=ACTIVE_RUN_STATUSES).update(result=result, reconciled_at=now)
        return True


def _record_recovery_result(run_id, *, accepted, now):
    with transaction.atomic():
        current = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id, status__in=ACTIVE_RUN_STATUSES).first()
        if current and not authoritative_run(current):
            result = dict(current.result or {})
            result["reconciliation_recovery"] = {**result.get("reconciliation_recovery", {}),
                "accepted": accepted, "checked_at": now.isoformat()}
            ContentFactoryRun.objects.filter(pk=current.pk).update(result=result)


def recover_stalled_run(run, *, base_url, headers, now):
    """Ask the worker once; after five minutes without progress, fence and refund."""
    if authoritative_run(run):
        return "authoritative_owned"
    previous = (run.result or {}).get("reconciliation_recovery") or {}
    requested_at = _timestamp(previous.get("requested_at"))
    if previous:
        if requested_at and now - requested_at < timedelta(minutes=5):
            return "waiting_for_recovery"
        from .run_state import ARTICLE_WORKFLOWS
        if getattr(run, "workflow", None) in ARTICLE_WORKFLOWS:
            return _stop_stalled_article(run, base_url=base_url, headers=headers, now=now)
        try:
            requests.post(f"{base_url}/api/runs/{run.run_id}/cancel", headers=headers,
                json={"reason": "worker_heartbeat_lost"}, timeout=(3, 15))
        except requests.RequestException:
            pass
        return "failed_stalled" if _finalize_run_failure(run.run_id,
            error="The article worker stopped reporting progress and recovery did not finish. Any charge is being refunded.",
            outcome="worker_recovery_exhausted", now=now) else "callback_won"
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
    if authoritative_run(run):
        return "authoritative_owned"
    from .article_publication_evidence import cancellation_receipt
    from .website_cancellation_retirement import expected_article_cancellation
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
    if authoritative_run(run):
        return None
    from .no_delivery_refunds import enabled, refund_decision, apply_refund_decision
    if enabled():
        return apply_refund_decision(run, refund_decision(run))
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
        if current is None or authoritative_run(current):
            return
        result = dict(current.result or {})
        terminal_receipt = result.get("article_terminal_refund")
        receipt = dict(terminal_receipt) if isinstance(terminal_receipt, dict) else {}
        if receipt.get("status") in {"refunded", "not_required"}:
            return
        if (current.run_request or {}).get("first_article_goal_operation_id"):
            # A legacy child outbox cannot credit the parent's shared spend after
            # a different repair child delivers. Preserve the obligation under
            # its original goal owner; the goal's own refund outbox settles it.
            current.result = {**result, "article_settlement_owner": "first_article_goal",
                "article_terminal_refund": {**receipt, "status": "deferred_to_goal"},
                "reconciliation_refund_pending": True}
            current.save(update_fields=["result"])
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


def _queue_denied_article_refunds(*, limit, now):
    """Reserve the credit of a paid run refused before delivery; its stop still decides.

    A refused run can end denied with its failure callback superseded, so no
    terminal callback reserves the obligation. The exhausted-run sweep then
    obtains the worker's bound stop receipt before ``_refund_failed_run`` credits.
    """
    from .article_publication_evidence import denied_refund_code
    from .first_article_entitlement import entitled_request
    from .run_state import ARTICLE_WORKFLOWS
    from organizations.models import Organization
    count = 0
    candidates = ContentFactoryRun.objects.filter(status="denied", workflow__in=ARTICLE_WORKFLOWS,
        updated_at__lt=now - _stale_after(), result__article_terminal_refund__isnull=True).filter(
        _legacy_delivery_rows("run_request")).order_by("updated_at")[:limit]
    for candidate in candidates:
        code = denied_refund_code(candidate)
        if not code:
            continue
        # Same lock order as _refund_failed_run; a callback may have queued or
        # settled this obligation, or recorded an effect, since selection.
        with transaction.atomic():
            if candidate.organization_id:
                Organization.objects.select_for_update().filter(pk=candidate.organization_id).first()
            run = ContentFactoryRun.objects.select_for_update().filter(pk=candidate.pk).first()
            if run is None or authoritative_run(run) or "article_terminal_refund" in (run.result or {}) or denied_refund_code(run) != code:
                continue
            run.result = {**(run.result or {}), "reconciliation_refund_pending": True,
                "article_terminal_refund": {"status": "pending", "paid_obligation": not entitled_request(run.run_request),
                    "job_id": run.run_id, "error_code": code[:100], "settlement_reason": "denied_without_delivery"}}
            run.save(update_fields=["result"])
        try:
            _refund_failed_run(run, reason=f"Article run was refused before delivery ({code}).")
        except Exception:
            logger.warning("content_factory_denied_refund_pending run_id=%s", run.run_id)
        count += 1
    return count


def _queue_unrecoverable_article_refunds(*, limit, now):
    """Reserve the credit of a paid run that failed with no way to continue; its stop still decides.

    Such a failure needs a user action the run cannot offer, and no callback
    reserves its obligation. The exhausted-run sweep then obtains the worker's
    bound stop receipt before ``_refund_failed_run`` credits.
    """
    from .article_publication_evidence import unrecoverable_refund_code
    from .first_article_entitlement import entitled_request
    from .run_state import ARTICLE_WORKFLOWS
    from organizations.models import Organization
    count = 0
    candidates = ContentFactoryRun.objects.filter(status="failed", workflow__in=ARTICLE_WORKFLOWS, resume_available=False,
        updated_at__lt=now - _stale_after(), result__article_terminal_refund__isnull=True).filter(
        _legacy_delivery_rows("run_request")).order_by("updated_at")[:limit]
    for candidate in candidates:
        from .no_delivery_refunds import enabled, refund_decision, apply_refund_decision
        if enabled():
            apply_refund_decision(candidate, refund_decision(candidate, now=now), now=now)
            continue
        code = unrecoverable_refund_code(candidate)
        if not code:
            continue
        # Same lock order as _refund_failed_run and a restart's reservation; a
        # callback, effect or replacement draft may have arrived since selection.
        with transaction.atomic():
            if candidate.organization_id:
                Organization.objects.select_for_update().filter(pk=candidate.organization_id).first()
            run = ContentFactoryRun.objects.select_for_update().filter(pk=candidate.pk).first()
            if (run is None or authoritative_run(run) or "article_terminal_refund" in (run.result or {}) or unrecoverable_refund_code(run) != code
                    or ContentFactoryRun.objects.filter(Q(run_request__original_billing_source_run_id=run.run_id)
                        | Q(run_request__billing_source_run_id=run.run_id)).exists()):
                continue
            run.result = {**(run.result or {}), "reconciliation_refund_pending": True,
                "article_terminal_refund": {"status": "pending", "paid_obligation": not entitled_request(run.run_request),
                    "job_id": run.run_id, "error_code": code[:100], "settlement_reason": "failed_without_recovery"}}
            run.save(update_fields=["result"])
        try:
            _refund_failed_run(run, reason=f"Article run failed with no way to continue ({code}).")
        except Exception:
            logger.warning("content_factory_unrecoverable_refund_pending run_id=%s", run.run_id)
        count += 1
    return count


def _queue_dispatch_rejected_article_refunds(*, limit, now):
    """Credit a paid run whose first snapshot the backend refused, once its key proves it.

    Content Factory fails that run locally without a terminal callback, so no
    obligation is reserved, and its stop endpoint cannot bind a scope the
    backend never merged. Its dispatch-key record, bound to this run, is the
    no-work proof. Any other answer keeps the charge for reconciliation.
    """
    from .article_publication_evidence import DISPATCH_REJECTED, dispatch_rejected_refund_candidate
    from .first_article_entitlement import entitled_request
    from .run_state import ARTICLE_WORKFLOWS
    from .vibe_marketing_views import _content_factory_remote_config, _lookup_content_factory_dispatch_by_key
    from organizations.models import Organization
    remote = _content_factory_remote_config()
    if not remote["enabled"]:
        return 0
    count = 0
    candidates = ContentFactoryRun.objects.filter(status="failed", workflow__in=ARTICLE_WORKFLOWS,
        result__error_code=DISPATCH_REJECTED, updated_at__lt=now - _stale_after(),
        result__article_terminal_refund__isnull=True).filter(
        Q(reconciled_at__isnull=True) | Q(reconciled_at__lt=now - _probe_interval())).filter(
        _legacy_delivery_rows("run_request")).order_by("updated_at")[:limit]
    for candidate in candidates:
        if not dispatch_rejected_refund_candidate(candidate):
            continue
        key = str(candidate.run_request["client_request_id"]).strip()
        outcome, payload = _lookup_content_factory_dispatch_by_key(remote, key)
        if outcome == "unknown":
            # An unreachable worker or a key still mid-claim proves nothing.
            ContentFactoryRun.objects.filter(pk=candidate.pk).update(reconciled_at=now)
            continue
        backend_code = str(payload.get("error") or "").removeprefix("backend_rejected:").strip()[:100]
        proved = bool(outcome == "rejected" and backend_code and str(payload.get("run_id") or "") == candidate.run_id
            and payload.get("run_status") == "failed")
        # Same lock order as _refund_failed_run; a restart may have reused the
        # charge, or a callback reserved the obligation, since selection.
        with transaction.atomic():
            if candidate.organization_id:
                Organization.objects.select_for_update().filter(pk=candidate.organization_id).first()
            run = ContentFactoryRun.objects.select_for_update().filter(pk=candidate.pk).first()
            if (run is None or authoritative_run(run) or "article_terminal_refund" in (run.result or {}) or not dispatch_rejected_refund_candidate(run)
                    or ContentFactoryRun.objects.filter(Q(run_request__original_billing_source_run_id=run.run_id)
                        | Q(run_request__billing_source_run_id=run.run_id)).exists()):
                continue
            result = {**(run.result or {}), "reconciliation_refund_pending": True,
                "article_terminal_refund": {"status": "pending" if proved else "needs_reconciliation",
                    "paid_obligation": not entitled_request(run.run_request), "job_id": run.run_id,
                    "settlement_reason": "dispatch_rejected_without_delivery" if proved else "dispatch_rejection_unconfirmed"}}
            if proved:
                result["dispatch_rejection_v1"] = {"version": 1, "run_id": run.run_id, "client_request_id": key,
                    "key_status": "failed", "backend_code": backend_code, "checked_at": now.isoformat()}
            run.result = result
            run.save(update_fields=["result"])
        count += 1
        if not proved:
            logger.warning("content_factory_dispatch_rejected_refund_unconfirmed run_id=%s outcome=%s", run.run_id, outcome)
            continue
        try:
            _refund_failed_run(run, reason=f"Article start was refused before any work began ({backend_code}).")
        except Exception:
            logger.warning("content_factory_dispatch_rejected_refund_pending run_id=%s", run.run_id)
    return count


def _settle_exhausted_article_runs(*, limit, now):
    """Ask the worker to fence exhausted work; elapsed time never proves no effects."""
    from .article_publication_evidence import TERMINAL_REFUND_STATUSES, exhausted_article_candidate, cancellation_receipt
    from .website_cancellation_retirement import expected_article_cancellation
    from .run_state import ARTICLE_WORKFLOWS
    from .vibe_marketing_views import _call_content_factory_run_action
    from .service_views import _apply_cancellation_receipt
    from .run_cancellation import cancellation_request_fields
    # Settling an exhausted or no-value run is a system stop (IF-20).
    reasons = cancellation_request_fields("system_stop", "system")
    count = 0
    candidates = ContentFactoryRun.objects.filter(status__in=["blocked", *sorted(TERMINAL_REFUND_STATUSES)], workflow__in=ARTICLE_WORKFLOWS,
        updated_at__lt=now - _stale_after()).filter(
        Q(reconciled_at__isnull=True) | Q(reconciled_at__lt=now - _probe_interval())).filter(legacy_event_rows()).order_by("updated_at")[:limit]
    for run in candidates:
        from .no_delivery_refunds import enabled, refund_decision, apply_refund_decision
        if enabled():
            decision = refund_decision(run, now=now)
            if decision.get('why') in {'retry_pending', 'policy_pending', 'goal_settlement_owned'}:
                continue
            apply_refund_decision(run, decision, now=now)
            # Publication-unknown still needs the original bound stop protocol.
            if decision.get('why') != 'publication_unresolved':
                continue
        if not exhausted_article_candidate(run):
            continue
        original_result = deepcopy(run.result)
        result = dict(original_result or {})
        attempts = result.get("article_settlement_attempts", 0)
        if type(attempts) is not int or attempts >= 3:
            continue
        claimed_result = {**result, "article_settlement_attempts": attempts + 1,
            "article_settlement_status": "needs_reconciliation" if attempts == 2 else "stop_pending"}
        if attempts == 2 and run.status in TERMINAL_REFUND_STATUSES:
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
                payload={"reason": "article_terminal_no_value" if run.status in TERMINAL_REFUND_STATUSES else "article_budget_exhausted",
                    **reasons, "expected_cancellation_v1": expected_article_cancellation(run)}, transport_errors_are_pending=True)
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
    for run in ContentFactoryRun.objects.filter(status__in=sorted(TERMINAL_REFUND_STATUSES), result__reconciliation_refund_pending=True).filter(_legacy_delivery_rows("run_request") |
            Q(result__article_cancellation_v1__purpose="article_cancellation")).filter(
            Q(result__article_terminal_refund__status__isnull=True) |
            ~Q(result__article_terminal_refund__status__in=["needs_reconciliation", "deferred_to_goal"])).filter(legacy_event_rows())[:limit]:
        try:
            # What was recorded about a stop decides on its points. Without it, only the order is known to have gone nowhere.
            if (run.run_request or {}).get("pending_billing_refund") and "article_terminal_refund" not in (run.result or {}):
                from .vibe_marketing_views import _process_pending_dispatch_refund
                _process_pending_dispatch_refund(run)
            else:
                _refund_failed_run(run, reason="run_reconciliation_failed")
        except Exception:
            logger.warning("content_factory_reconciliation_refund_pending run_id=%s", run.run_id)


def _reconcile_orphan_operations(*, limit, now):
    from .website_models import WebsiteConnectionOperation
    from .dispatch_models import ContentFactoryDispatchOutbox
    from .dispatch_outbox import dispatch_failure_details
    count = 0
    pending_refunds = WebsiteConnectionOperation.objects.filter(action__in=["workflow", "restart"], state="failed",
        receipt__refund_pending=True).filter(_legacy_delivery_rows("payload")).select_related("connection__organization")[:limit]
    for op in pending_refunds:
        try:
            _refund_orphan_operation(op)
        except Exception:
            logger.warning("content_factory_orphan_refund_pending operation_id=%s", op.pk)
    setup_reviews = Q(action="workflow", payload__workflow="article_system_setup", payload__review_update_operation_id__isnull=False)
    operations = WebsiteConnectionOperation.objects.filter(action__in=["workflow", "restart"], state__in=["pending", "running"],
        created_at__lt=now - timedelta(minutes=10)).filter(_legacy_delivery_rows("payload") | setup_reviews).filter(
            Q(payload__run_id__isnull=True) | Q(payload__run_id="")).select_related("connection__organization")[:limit]
    for op in operations:
        key = op.payload.get("client_request_id")
        if key and ContentFactoryDispatchOutbox.objects.filter(client_request_id=key,
                state__in=["pending", "delivering", "refund_pending", "awaiting_resolution"]).exists():
            continue
        run = ContentFactoryRun.objects.filter(organization_id=op.connection.organization_id, run_request__client_request_id=key).first() if key else None
        setup_review = _is_legacy_setup_review(op)
        if run and not setup_review:
            continue
        if setup_review:
            outcome, remote_payload = _lookup_setup_review_child(op, run)
        else:
            outcome, remote_payload = _lookup_orphan_child(op)
        if outcome == "started":
            try:
                _adopt_orphan_child(op, remote_payload)
            except Exception:
                logger.warning("content_factory_orphan_adoption_pending operation_id=%s", op.pk)
            continue
        if outcome not in {"not_received", "received_not_started", "rejected"}:
            WebsiteConnectionOperation.objects.filter(pk=op.pk, state=op.state, updated_at=op.updated_at).update(
                receipt={**op.receipt, "status": "dispatch_reconciliation_pending", "remote_outcome_unknown": True,
                    "dispatch_outcome": "unknown"}, updated_at=now)
            continue
        code, message = dispatch_failure_details(outcome, remote_payload)
        receipt = {**op.receipt, "status": "failed", "reason_code": code, "dispatch_outcome": outcome,
                   "message": message, "refund_pending": True}
        if setup_review:
            changed = _settle_setup_review_no_work(op, receipt, now)
        else:
            changed = WebsiteConnectionOperation.objects.filter(pk=op.pk, state=op.state, updated_at=op.updated_at).update(
                state="failed", receipt=receipt, updated_at=now)
        if changed:
            count += 1
            try:
                _refund_orphan_operation(op)
            except Exception:
                logger.warning("content_factory_orphan_refund_pending operation_id=%s", op.pk)
    return {"failed_orphan_receipts": count}


def _lookup_orphan_child(op):
    """A missing child does not prove that a timed-out POST was rejected."""
    if _operation_has_event_owner(op):
        return "unknown", {}
    from .vibe_marketing_views import _content_factory_remote_config, _lookup_content_factory_dispatch_by_key
    key = op.payload.get("client_request_id")
    if not key:
        return "unknown", {}
    remote = _content_factory_remote_config()
    if not remote["enabled"]:
        return "unknown", {}
    return _lookup_content_factory_dispatch_by_key(remote, key)


def _is_legacy_setup_review(operation):
    return (operation.action == "workflow" and operation.payload.get("workflow") == "article_system_setup"
            and "review_update_operation_id" in operation.payload)


def _setup_review_dispatch(operation, *, lock_parent=False, observe_setup_merge=False):
    """Derive a child only from a saved website operation and its parent's dispatch contract."""
    from .run_revision_child_admission import reviewed_update_child_id
    from .run_ownership import owner_receipt
    from .website_connections import contract_for, scoped_run_contract
    from .website_contract import SHA_PATTERN, connection_contract

    if not _is_legacy_setup_review(operation):
        return None
    website = operation.connection
    saved = operation.payload
    batch, source_id = saved.get("review_update_operation_id"), saved.get("source_run_id")
    candidate = saved.get("setup_review_candidate_v1")
    if (not isinstance(batch, str) or not re.fullmatch(r"[\w-]{8,100}", batch)
            or not isinstance(source_id, str) or not source_id
            or saved.get("client_request_id") != "review-" + batch
            or operation.generation != website.generation
            or saved.get("branch") != website.branch or saved.get("app_root") != website.app_root
            or (not observe_setup_merge and saved.get("configuration_revision") != website.configuration_version)
            or saved.get("repository_id") != website.repository_id or not isinstance(candidate, dict)
            or candidate.get("default_sha") != saved.get("expected_source_sha")
            or any(not SHA_PATTERN.fullmatch(str(candidate.get(key) or "")) for key in ("default_sha", "candidate_sha"))):
        return None
    runs = ContentFactoryRun.objects.select_for_update() if lock_parent else ContentFactoryRun.objects
    source = runs.filter(run_id=source_id, organization_id=website.organization_id, workflow="article_system_setup",
                         domain=website.organization.domain, github_repo__iexact=website.github_repo).first()
    if source is None or owner_receipt(source) is not None:
        return None
    binding = connection_contract(scoped_run_contract(source))
    expected = contract_for(website)
    if any(binding.get(key) != expected[key] for key in ("website_connection_id", "connection_generation", "repository_id")):
        return None
    fields = {**binding, "operation_id": str(operation.pk), "operation_attempt": saved.get("attempt", 1),
              "deletion_epoch": saved.get("deletion_epoch", 0), "client_request_id": saved["client_request_id"],
              **{key: saved[key] for key in ("branch", "app_root", "configuration_revision", "expected_source_sha", "setup_review_candidate_v1")}}
    entry = ((source.result or {}).get("article_review_updates") or {}).get(batch) or {}
    child_id = reviewed_update_child_id(source_id, batch, setup=True)
    dispatch = entry.get("dispatchContract")
    if (not isinstance(dispatch, dict) or any(dispatch.get(key) != value for key, value in fields.items())
            or entry.get("status") not in {"submitted", "accepted"}
            or entry.get("revisionRunId") not in (None, "", child_id)
            or saved.get("run_id") not in (None, "", child_id)):
        return None
    return source, entry, child_id, {**fields, "source_run_id": source_id, "source_setup_run_id": source_id,
                                   "feedback_batch_id": batch, "review_update_operation_id": batch}


def _lookup_setup_review_child(operation, existing):
    """A legacy review POST may exist without an entry in CF's dispatch key index."""
    from .article_review_views import remote_review
    from .vibe_marketing_views import _content_factory_remote_config, _lookup_content_factory_dispatch_by_key

    dispatch = _setup_review_dispatch(operation)
    if dispatch is None or _operation_has_event_owner(operation):
        return "unknown", {}
    source, _, child_id, fields = dispatch
    if existing:
        return ("started", {"run_id": child_id}) if existing.run_id == child_id else ("unknown", {})
    remote = _content_factory_remote_config()
    if not remote["enabled"]:
        return "unknown", {}
    try:
        response = requests.get(f"{remote['base_url']}/api/runs/{child_id}", headers=_remote_headers(), timeout=(3, 5))
        result = response.json() if response.status_code == 200 else None
        if response.status_code not in (200, 404):
            return "unknown", {}
        outcome, keyed = _lookup_content_factory_dispatch_by_key(remote, fields["client_request_id"])
        if outcome == "started" and keyed.get("run_id") != child_id:
            return "unknown", {}
        if (isinstance(result, dict) and result.get("run_id") == child_id
                and result.get("workflow") == "article_system_setup" and outcome == "started"):
            return "started", {"run_id": child_id}
        snapshot = remote_review(source)
    except (requests.RequestException, ValueError):
        return "unknown", {}
    candidate = fields["setup_review_candidate_v1"]
    checks = {"revision": "draft_revision", "setupPreviewRevision": "visual_revision", "baseCommit": "default_sha",
              "candidateCommit": "candidate_sha", "sourceRef": "candidate_branch"}
    if not isinstance(snapshot, dict) or any(snapshot.get(key) != candidate.get(value) for key, value in checks.items()):
        return "unknown", {}
    if (isinstance(result, dict) and result.get("run_id") == child_id and result.get("workflow") == "article_system_setup"
            and snapshot.get("revisionRunId") == snapshot.get("latestRunId") == child_id):
        return "started", {"run_id": child_id}
    if (response.status_code == 404 and outcome in {"not_received", "received_not_started", "rejected"}
            and not any(snapshot.get(key) for key in ("revisionRunId", "previewPending", "pendingUpdate", "latestRunId"))):
        return outcome, keyed
    return "unknown", {}


def restart_receipt_resolution(outcome):
    """Release only the restart's provisional reuse; it created no new debit."""
    return "completed" if outcome == "started" else "failed" if outcome in {"not_received", "received_not_started", "rejected"} else "pending"


def _reconcile_restart_receipts(*, limit, now):
    """Close original-run receipts even when the web request died before its final write."""
    from .vibe_marketing_views import _content_factory_remote_config, _lookup_content_factory_dispatch_by_key, _create_local_run
    from .website_models import WebsiteConnectionOperation
    from .dispatch_outbox import dispatch_failure_details
    settled = 0
    candidates = ContentFactoryRun.objects.filter(result__restart_receipt__state="pending",
        updated_at__lt=now - timedelta(minutes=10)).filter(_legacy_delivery_rows("run_request"))[:limit]
    for original in candidates:
        receipt = (original.result or {}).get("restart_receipt") or {}
        key = str(receipt.get("client_request_id") or "")
        if not key:
            outcome, body = "unknown", {}
        else:
            child = ContentFactoryRun.objects.filter(organization_id=original.organization_id,
                domain=original.domain, run_request__client_request_id=key).exclude(run_id=key).first()
            if child:
                outcome, body = "started", {"run_id": child.run_id}
            else:
                remote = _content_factory_remote_config()
                if not remote["enabled"]:
                    continue
                try:
                    outcome, body = _lookup_content_factory_dispatch_by_key(remote, key)
                except Exception:
                    continue
        state = restart_receipt_resolution(outcome)
        if state == "pending":
            continue
        child_id = str(body.get("run_id") or "")
        if state == "completed" and child_id:
            operation = WebsiteConnectionOperation.objects.select_related("connection__organization").filter(
                connection__organization_id=original.organization_id, action="workflow", payload__client_request_id=key).first()
            try:
                if operation:
                    child = _adopt_orphan_child(operation, body)
                else:
                    dispatch_payload = receipt.get("dispatch_payload") or original.run_request or {}
                    child = _create_local_run(workflow="article_generation", domain=original.domain, github_repo=original.github_repo,
                        payload={**dispatch_payload, "client_request_id": key, "original_billing_source_run_id": original.run_id,
                            "restart_source_run_id": original.run_id}, remote_data={**body, "dispatch_recovered_by_key": True})
                child_id = child.run_id
            except Exception:
                continue
        with transaction.atomic():
            current = ContentFactoryRun.objects.select_for_update().filter(pk=original.pk).first()
            saved = (current.result or {}).get("restart_receipt") if current else None
            if not current or authoritative_run(current) or not saved or saved.get("client_request_id") != key or saved.get("state") != "pending":
                continue
            receipt = {**saved, "state": state, "reused_authorization": "accepted" if state == "completed" else "released",
                "finished_at": now.isoformat(), "reconciled": True, "charged": False, "dispatch_outcome": outcome}
            if child_id:
                receipt["child_run_id"] = child_id
            if state == "failed":
                receipt["error_code"], receipt["message"] = dispatch_failure_details(outcome, body, refund=False)
            current.result = {**current.result, "restart_receipt": receipt}
            if state == "completed":
                count = saved.get("user_action_count")
                existing_count = current.result.get("user_action_count")
                existing_count = existing_count if type(existing_count) is int and existing_count >= 0 else 0
                if type(count) is not int or count < 0:
                    count = existing_count + 1
                current.result.update(restart_child_run_id=child_id, user_action_count=max(existing_count, count))
                child = ContentFactoryRun.objects.select_for_update().filter(run_id=child_id, organization_id=current.organization_id).first()
                if child and not authoritative_run(child):
                    child_count = (child.result or {}).get("user_action_count")
                    child_count = child_count if type(child_count) is int and child_count >= 0 else 0
                    child.result = {**(child.result or {}), "user_action_count": max(child_count, count)}
                    child.run_request = {**{key: value for key, value in (current.run_request or {}).items() if key.startswith("roo_points_")},
                        **(child.run_request or {}), "original_billing_source_run_id": current.run_id,
                        "restart_source_run_id": current.run_id}
                    child.save(update_fields=["result", "run_request"])
            current.save(update_fields=["result"])
            settled += 1
    return settled


def _adopt_orphan_child(op, remote_payload):
    if _operation_has_event_owner(op):
        raise ValueError("The admitted event owner retains this dispatch identity.")
    if _is_legacy_setup_review(op):
        return _adopt_setup_review_child(op, remote_payload)
    from .vibe_marketing_views import _create_local_run
    from .website_connections import contract_for
    from .website_operations import bind_operation_run
    payload = {**contract_for(op.connection), "connection_generation": op.generation,
        "repository_id": op.payload.get("repository_id") or op.connection.repository_id,
        "github_installation_id": op.payload.get("installation_id") or op.connection.installation_id,
        "domain": op.connection.organization.domain, "github_repo": op.connection.github_repo,
        "client_request_id": op.payload["client_request_id"], "operation_id": str(op.pk),
        "operation_attempt": op.payload.get("attempt", 1), "deletion_epoch": op.payload.get("deletion_epoch", 0)}
    run = _create_local_run(workflow=op.payload.get("workflow") or "article_generation",
        domain=op.connection.organization.domain, github_repo=op.connection.github_repo,
        payload=payload, remote_data={**remote_payload, "dispatch_recovered_by_key": True})
    bind_operation_run(op, run)
    return run


def _setup_review_operation_scope(operation):
    from .website_connections import contract_for

    return {**contract_for(operation.connection), "connection_generation": operation.generation,
            "operation_id": str(operation.pk), "operation_attempt": operation.payload.get("attempt", 1),
            "deletion_epoch": operation.payload.get("deletion_epoch", 0)}


def _lock_setup_review_operation(operation):
    from .website_models import WebsiteConnectionOperation

    return WebsiteConnectionOperation.objects.select_for_update(of=("self",)).select_related("connection__organization").filter(
        pk=operation.pk, updated_at=operation.updated_at, state__in=("pending", "running"),
    ).first()


def _update_setup_review_batch(source, batch, entry, *, status, child_id=None):
    result = dict(source.result or {})
    updates = dict(result["article_review_updates"])
    updates[batch] = {**entry, "status": "accepted" if child_id else "failed", "revisionRunId": child_id}
    result["article_review_updates"] = updates
    current = result.get("component_feedback_latest_batch") or {}
    if current.get("id") == batch and current.get("status") == "submitted" and not current.get("revisionRunId"):
        result["component_feedback_latest_batch"] = {**current, "status": status, "revisionRunId": child_id}
    ContentFactoryRun.objects.filter(pk=source.pk).update(result=result)


def _settle_setup_review_no_work(operation, receipt, now):
    from .models import VibeMarketingComponentComment, VibeMarketingComponentCommentStatus
    from .website_connections import authority_guard
    from .website_contract import WebsiteAuthorityError

    try:
        with authority_guard(_setup_review_operation_scope(operation), action="read"):
            current = _lock_setup_review_operation(operation)
            dispatch = _setup_review_dispatch(current, lock_parent=True) if current else None
            if dispatch is None:
                return False
            source, entry, child_id, fields = dispatch
            if (entry.get("status") != "submitted" or entry.get("revisionRunId")
                    or ContentFactoryRun.objects.filter(Q(run_id=child_id) | Q(
                        organization_id=source.organization_id, run_request__client_request_id=fields["client_request_id"])).exists()):
                return False
            batch = fields["review_update_operation_id"]
            _update_setup_review_batch(source, batch, entry, status="failed")
            VibeMarketingComponentComment.objects.filter(
                run=source, id__in=entry.get("commentIds") or [], batch_id=batch,
                status=VibeMarketingComponentCommentStatus.SUBMITTED,
            ).update(status=VibeMarketingComponentCommentStatus.DRAFT, batch_id="", updated_at=now)
            current.state, current.receipt = "failed", receipt
            current.save(update_fields=["state", "receipt", "updated_at"])
            return True
    except WebsiteAuthorityError:
        return False


def _adopt_setup_review_child(operation, remote_payload):
    from .run_ownership import owner_receipt
    from .vibe_marketing_views import _create_local_run_authorized
    from .website_connections import authority_guard
    from .website_operations import bind_operation_run

    with authority_guard(_setup_review_operation_scope(operation), action="read"):
        current = _lock_setup_review_operation(operation)
        dispatch = _setup_review_dispatch(current, lock_parent=True) if current else None
        if dispatch is None:
            raise ValueError("The saved website review changed before child reconciliation.")
        source, entry, child_id, fields = dispatch
        if remote_payload.get("run_id") != child_id:
            raise ValueError("The lookup did not identify the expected setup review child.")
        existing = ContentFactoryRun.objects.select_for_update().filter(run_id=child_id).first()
        if existing and (owner_receipt(existing) is not None or existing.organization_id != source.organization_id
                or existing.workflow != "article_system_setup" or existing.domain != source.domain
                or existing.github_repo != source.github_repo or any(key in (existing.run_request or {})
                    and existing.run_request[key] != value for key, value in fields.items())):
            raise ValueError("The local child has different website review authority.")
        payload = {**fields, "domain": source.domain, "github_repo": source.github_repo}
        child = _create_local_run_authorized(workflow="article_system_setup", domain=source.domain,
            github_repo=source.github_repo, payload=payload, remote_data={"run_id": child_id, "dispatch_recovered_by_key": True},
            preserve_existing=True)
        if existing is not None and any(key not in (child.run_request or {}) for key in fields):
            child.run_request = {**payload, **(child.run_request or {})}
            child.save(update_fields=["run_request"])
        bind_operation_run(current, child)
        if entry.get("status") == "submitted":
            _update_setup_review_batch(source, fields["review_update_operation_id"], entry, status="running", child_id=child_id)
        return child


def _refund_orphan_operation(op):
    """Retry a failed receipt's idempotent refund until its saved spend settles."""
    if _operation_has_event_owner(op):
        return
    from roo.models import Ledger
    from integrations.services.article_generation import refund_content_factory_request_for_user
    from .website_models import WebsiteConnectionOperation
    key = op.payload.get("client_request_id")
    ledger = Ledger.objects.filter(idempotency_key=f"content_factory:charge:{key}", kind="SPEND",
        source="CONTENT_FACTORY").select_related("user").first() if key else None
    if ledger and ledger.user:
        refund_content_factory_request_for_user(user=ledger.user, actor_id=ledger.created_by_slack_id or "",
            article_request={"client_request_id": key}, resolved_domain=op.connection.organization.domain,
            reason="Article dispatch did not create a run.")
    with transaction.atomic():
        current = WebsiteConnectionOperation.objects.select_for_update().filter(pk=op.pk, state="failed").first()
        if current:
            current.receipt = {**current.receipt, "refund_pending": False, "refund_settled": bool(ledger)}
            current.save(update_fields=["receipt", "updated_at"])


def _operation_has_event_owner(op):
    """A legacy operation sweep cannot race an admitted run's key owner."""
    key = (op.payload or {}).get("client_request_id")
    website = getattr(op, "connection", None)
    if not key or website is None:
        return False
    return ContentFactoryRun.objects.filter(organization_id=website.organization_id,
        result__run_owner_v1__authority__event_protocol=1,
        result__run_owner_v1__identity__dispatch_key=key).exists()


def _read_fixed_redrive_state(run, *, url, headers):
    from .run_state import stale_execution_event
    from .website_connections import scoped_run_contract
    from workflow_runs.status import normalize_run_status

    response = requests.get(url, headers=headers, timeout=(3, 10))
    payload = response.json() if response.status_code == 200 else None
    if not isinstance(payload, dict) or payload.get("run_id") != run.run_id:
        return None
    workflow = payload.get("workflow")
    if workflow != run.workflow and (run.workflow, workflow) != ("article_generation", "direct_generate"):
        return None
    if not isinstance(payload.get("status"), str) or payload["status"] not in (
        RUN_STATUSES | PLATFORM_EXTENSIONS | set(EXTERNAL_LABELS.values())
    ):
        return None
    binding = scoped_run_contract(run)
    request = payload.get("run_request") or {}
    if not isinstance(request, dict):
        return None
    for field in ("website_connection_id", "connection_generation", "repository_id",
                  "operation_id", "operation_attempt", "deletion_epoch", "expected_source_sha"):
        if any(field in info and info[field] != binding.get(field) for info in (payload, request)):
            return None
    for field in ("domain", "github_repo"):
        saved = str(binding.get(field) or "").casefold()
        if any(info.get(field) and str(info[field]).casefold() != saved for info in (payload, request)):
            return None
    snapshot = {**payload, "status": normalize_run_status(payload["status"]), "workflow": run.workflow}
    return None if stale_execution_event(run.result, snapshot, saved_status=run.status) else snapshot


def _observe_fixed_redrive(run, *, url, headers):
    """Resolve a response race using the worker snapshot without a second resume."""
    from .run_state import execution_version

    snapshot = _read_fixed_redrive_state(run, url=url, headers=headers)
    if snapshot is not None and (
        snapshot["status"] != "blocked" or execution_version(snapshot) != execution_version(run.result)
    ):
        _adopt_remote_payload(run, snapshot)


def _redrive_fixed_runs(*, limit, now):
    base_url = _remote_base_url()
    if not base_url:
        return 0
    from .failure_policy_engine import owns_recovery
    from .run_state import execution_version
    from .website_contract import WebsiteAuthorityError
    from .website_operations import advance_workflow_attempt

    probe_before = now - _probe_interval()
    due_probe = Q(reconciled_at__isnull=True) | Q(reconciled_at__lt=probe_before)
    codes = list({**REDRIVE_AFTER, **getattr(settings, "CONTENT_FACTORY_REDRIVE_AFTER", {})})
    known_failure = (Q(result__error_code__in=codes) | (
        (Q(result__error_code__isnull=True) | Q(result__error_code="")) &
        Q(result__authority_denied__code__in=codes)))
    first_attempt = (
        Q(updated_at__lt=now - _stale_after()) & known_failure
        & (Q(result__sweep_redrive_attempted__isnull=True) | Q(result__sweep_redrive_attempted=False))
    )
    # Watch a recent ambiguous submission read-only. A delayed acknowledgement
    # must not grant another resume, even once this observation window closes.
    recent_submission = Q(result__sweep_redrive_attempted=True, updated_at__gte=now - timedelta(minutes=15))
    candidates = list(ContentFactoryRun.objects.filter(status="blocked", workflow__in=DURABLY_READABLE_WORKFLOWS)
        .filter(_legacy_delivery_rows("run_request"), due_probe, first_attempt | recent_submission)
        .order_by(F("reconciled_at").asc(nulls_first=True), "pk")[:limit])
    candidates = [run for run in candidates if not owns_recovery(run, now=now)]
    if not candidates:
        return 0
    headers = _remote_headers()
    try:
        response = requests.get(f"{base_url}/health", headers=headers, timeout=(3, 10))
        if response.status_code != 200:
            return 0
        version = (response.json().get("runtime") or {}).get("version")
    except (requests.RequestException, ValueError):
        return 0
    count = 0
    for run in candidates:
        result = run.result or {}
        code = result.get("error_code") or (result.get("authority_denied") or {}).get("code")
        if not result.get("sweep_redrive_attempted") and not fixed_failure_can_redrive(code, version):
            continue
        url = f"{base_url}/api/runs/{run.run_id}"
        try:
            claimed_probe = ContentFactoryRun.objects.filter(
                pk=run.pk, status="blocked", updated_at=run.updated_at,
            ).filter(_legacy_delivery_rows("run_request"), due_probe).update(reconciled_at=now)
            if not claimed_probe:
                continue
            if result.get("sweep_redrive_attempted"):
                _observe_fixed_redrive(run, url=url, headers=headers)
                continue
            snapshot = _read_fixed_redrive_state(run, url=url, headers=headers)
            if snapshot is None:
                continue
            if snapshot["status"] not in {"blocked", "failed"} or execution_version(snapshot) != execution_version(result):
                _adopt_remote_payload(run, snapshot)
                continue
            if snapshot.get("resume_available") is not True:
                if snapshot["status"] != "blocked":
                    _adopt_remote_payload(run, snapshot)
                continue

            advance_workflow_attempt(run, sweep_redrive_version=version)
            try:
                response = requests.post(f"{url}/resume", headers=headers, timeout=(3, 30))
                if response.status_code in {200, 202}:
                    reply = response.json()
                    if (isinstance(reply, dict) and reply.get("run_id") == run.run_id
                            and reply.get("status") == "queued" and not reply.get("already_queued")):
                        count += 1
            except (requests.RequestException, ValueError):
                pass  # The worker may have accepted the request before the reply was lost.
            _observe_fixed_redrive(run, url=url, headers=headers)
        except (WebsiteAuthorityError, requests.RequestException, ValueError):
            continue
        except Exception:
            logger.warning("content_factory_sweep_redrive_unavailable run_id=%s", run.run_id)
    return count


def report_repeated_refusals(*, limit, now):
    """Persist an actionable alert once per incident; delivery is an operator concern."""
    count = 0
    for run in ContentFactoryRun.objects.filter(updated_at__gte=now - timedelta(minutes=10))[:max(limit, 100)]:
        result = run.result or {}
        events = result.get("authority_refusals") or []
        recent = [value for value in events if isinstance(value, dict) and (stamp := _timestamp(value.get("at")))
            and stamp >= now - timedelta(minutes=10)]
        if len(recent) > 3 and not result.get("refusal_alert_reported"):
            ContentFactoryRun.objects.filter(pk=run.pk, updated_at=run.updated_at).update(
                result={**result, "refusal_alert_reported": now.isoformat()})
            logger.error("content_factory_repeated_refusals run_id=%s count=%s", run.run_id, len(recent))
            count += 1
    _deliver_pending_refusal_alerts(limit=limit, now=now)
    return count


def _deliver_pending_refusal_alerts(*, limit, now):
    """Send configured ops alerts outside locks, retaining bounded delivery receipts."""
    from uuid import NAMESPACE_URL, uuid5
    import re
    channel = str(getattr(settings, "CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID", "") or "").strip()
    if not re.fullmatch(r"[CGD][A-Z0-9]{8,}", channel):
        return 0
    from integrations.services.slack import SlackService
    candidates = ContentFactoryRun.objects.filter(updated_at__gte=now - timedelta(days=1),
        result__refusal_alert_reported__isnull=False)[:limit]
    delivered = 0
    for candidate in candidates:
        with transaction.atomic():
            run = ContentFactoryRun.objects.select_for_update().get(pk=candidate.pk)
            receipt = (run.result or {}).get("refusal_alert_delivery") or {}
            lease = _timestamp(receipt.get("next_attempt_at"))
            if receipt.get("status") == "sent" or receipt.get("attempts", 0) >= 3 or lease and lease > now:
                continue
            receipt = {**receipt, "status": "delivering", "attempts": receipt.get("attempts", 0) + 1,
                "next_attempt_at": (now + timedelta(minutes=5)).isoformat(),
                "client_msg_id": receipt.get("client_msg_id") or str(uuid5(NAMESPACE_URL,
                    f"mlai-content-refusal:{run.run_id}:{run.result['refusal_alert_reported']}"))}
            run.result = {**run.result, "refusal_alert_delivery": receipt}
            run.save(update_fields=["result"])
        # No founder email, article text, provider body or credential is included.
        codes = sorted({str(item.get("code", "unknown")) for item in run.result.get("authority_refusals", [])
            if isinstance(item, dict) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", str(item.get("code", "")))})
        safe_id = re.sub(r"[^A-Za-z0-9_:.-]", "_", str(run.run_id))[:100]
        safe_workflow = re.sub(r"[^a-z0-9_]", "_", str(run.workflow))[:50]
        text = f"Content Factory run {safe_id} exceeded 3 authority refusals in 10 minutes. Workflow: {safe_workflow}. Codes: {', '.join(codes[:8])}."
        try:
            response = SlackService.get_client().chat_postMessage(channel=channel, text=text,
                client_msg_id=receipt["client_msg_id"], unfurl_links=False, unfurl_media=False)
            message_id = str(response.get("ts") or "")
            if not response.get("ok") or not message_id:
                raise ValueError("Ops alert delivery was not acknowledged.")
            receipt.update(status="sent", message_id=message_id, channel_id=channel)
            delivered += 1
        except Exception:
            receipt["status"] = "needs_attention" if receipt["attempts"] >= 3 else "pending"
            logger.warning("content_factory_ops_alert_delivery_pending run_id=%s", run.run_id)
        with transaction.atomic():
            current = ContentFactoryRun.objects.select_for_update().filter(pk=run.pk).first()
            saved = (current.result or {}).get("refusal_alert_delivery") if current else None
            if current and saved and saved.get("client_msg_id") == receipt["client_msg_id"] and saved.get("attempts") == receipt["attempts"]:
                current.result = {**current.result, "refusal_alert_delivery": receipt}
                current.save(update_fields=["result"])
    return delivered
