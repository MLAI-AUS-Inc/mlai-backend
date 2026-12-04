"""Durable, run-scoped jobs for capturing immutable Pulse evidence."""

import hashlib
import logging
from datetime import date, timedelta
from uuid import uuid4

from django.db import DatabaseError, connection, transaction
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from integrations.services.external_connectors import ConnectorOAuthError
from startup_updates.activity_scope import require_month_source_contract
from startup_updates.models import MonthlyUpdateDraft, SourceExtractionReceipt
from startup_updates.revisions import RevisionConflict
from startup_updates.update_identity import run_update

logger = logging.getLogger(__name__)
PROVIDER = "pulse_snapshot_queue_v1"
FINGERPRINT = hashlib.sha256(PROVIDER.encode()).hexdigest()
PENDING = "queued"
FAILED = "failed"


class InputsChanged(Exception):
    """Discard this speculative capture and read the replacement input."""


class Superseded(Exception):
    """Another execution pinned the evidence or erased this job."""


def _jobs():
    return SourceExtractionReceipt.objects.filter(
        provider=PROVIDER, fingerprint=FINGERPRINT
    )


def enqueue_response(run):
    # This is reached under the normal run and source-authority locks. Each
    # authorized poll reads the same row, regardless of the current Valley token.
    job, _ = _jobs().get_or_create(
        organization_id=run.organization_id,
        run=run,
        source_id=run.run_id,
        provider=PROVIDER,
        fingerprint=FINGERPRINT,
        defaults={
            "extraction_version": PENDING,
            "output": {"generation": uuid4().hex, "attempts": 0},
        },
    )
    if job.extraction_version == FAILED:
        return Response(
            {"code": "PULSE_SNAPSHOT_CAPTURE_FAILED", "detail": job.output["detail"]},
            status=409,
        )
    return Response({"snapshotPending": True}, status=202)


def source_changed(run_pk):
    """Invalidate in-flight capture when a run's normalized receipt changes in place."""
    _jobs().filter(run_id=run_pk).update(
        output={"generation": uuid4().hex, "attempts": 0},
        extraction_version=PENDING,
        created_at=timezone.now(),
    )


def _capture_identity(run):
    from startup_updates.monthly_snapshot_archive import _encoded_value

    result = run.result or {}
    selected = {
        name: result.get(name) for name in ("source_evidence", "skipped_sources")
    }
    if isinstance(result.get("update_candidates"), (list, dict)):
        selected["update_candidates"] = result["update_candidates"]
    else:
        selected.update(
            {name: result.get(name) for name in ("curation", "founder_review")}
        )
    values = [run.domain, run.organization_id, run.run_request, selected]
    digest = hashlib.sha256()
    for piece in _encoded_value(values):
        digest.update(piece)
    return digest.digest()


def _authorized_job_run(job):
    from content_factory.run_ownership import OWNER_RESULT_KEY
    from startup_updates.api_views import _locked_pipeline_run_context
    from startup_updates.run_queue import is_held
    from startup_updates import receipt_rows

    # The queue is owned by Django and may outlive many Valley leases. Connector
    # authority, membership and source range still follow the same locking rules.
    run, organization, *_ = _locked_pipeline_run_context(
        job.source_id, capture_job=True
    )
    if (
        run.pk != job.run_id
        or organization.pk != job.organization_id
        or run.organization_id != organization.pk
        or OWNER_RESULT_KEY in (run.result or {})
        or is_held(run)
        or run.status not in {"running", "queued"}
        or run.run_request.get("data_deleted")
    ):
        raise RevisionConflict("This update no longer accepts snapshot captures.")
    require_month_source_contract(run.run_request)
    if run.run_request.get("evidence_snapshots") is not None:
        raise Superseded
    if "source_evidence_refresh" in (run.step_order or []) and not run.run_request.get(
        "source_evidence_refreshed"
    ):
        raise InputsChanged
    if any(
        item.get("output") is None
        for item in (run.result or {}).get("source_evidence", {}).values()
    ):
        raise InputsChanged
    if receipt_rows.enabled(run) and receipt_rows.has_pending_receipts(run):
        raise InputsChanged
    return run, organization


def _draft_pin(run, month, *, lock=False):
    draft = run_update(run, month)
    if draft is not None and lock:
        draft = (
            MonthlyUpdateDraft.objects.select_for_update()
            .only("current_revision_id")
            .get(pk=draft.pk)
        )
    revision = draft.current_revision_id if draft is not None else None
    if run.run_request.get("update_id") and revision != run.run_request.get(
        "base_revision"
    ):
        raise RevisionConflict("The update changed after generation started.")
    return draft.pk if draft else None, revision


def _try_capture(job):
    from startup_updates.revisions import capture_snapshot

    with transaction.atomic():
        run, organization = _authorized_job_run(job)
        months = [
            date.fromisoformat(value) for value in run.run_request["draft_months"]
        ]
        revisions = {month: _draft_pin(run, month) for month in months}
    identity = _capture_identity(run)
    # Rolling back this transaction also removes speculative fragments, keeping
    # snapshots shared by older runs intact. Hold no authority or run-row lock
    # during report generation. The advisory lock dies with this transaction or
    # a crashed worker connection, even through a transaction-pooled database.
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                    [f"pulse-snapshot-job:{job.pk}"],
                )
                if not cursor.fetchone()[0]:
                    return False
        elif not _jobs().select_for_update().filter(pk=job.pk).exists():
            return False
        if (
            not _jobs()
            .filter(pk=job.pk, extraction_version=PENDING, output=job.output)
            .exists()
        ):
            return False
        snapshots = {
            month: capture_snapshot(organization, month, run=run) for month in months
        }
        fresh, organization = _authorized_job_run(job)
        if (
            not _jobs()
            .filter(pk=job.pk, extraction_version=PENDING, output=job.output)
            .exists()
        ):
            raise InputsChanged
        if _capture_identity(fresh) != identity:
            raise InputsChanged
        pins = {}
        for month, snapshot in snapshots.items():
            if _draft_pin(fresh, month, lock=True) != revisions[month]:
                raise RevisionConflict("The update changed during snapshot capture.")
            require_month_source_contract(fresh.run_request, snapshot=snapshot)
            pins[month.isoformat()] = {
                "snapshot_id": snapshot.pk,
                "expected_revision": revisions[month][1],
            }
        fresh.run_request = {**fresh.run_request, "evidence_snapshots": pins}
        fresh.save(update_fields=("run_request", "updated_at"))
        _jobs().filter(pk=job.pk).delete()
    return True


def _attempt(job):
    expected = _jobs().filter(pk=job.pk, extraction_version=PENDING, output=job.output)
    try:
        return _try_capture(job)
    except Superseded:
        expected.delete()
    except (RevisionConflict, ConnectorOAuthError, Http404, ValidationError) as error:
        # Only controlled text tailored to the two common founder actions is
        # exposed. A service exception can contain credentials or source text.
        changed = (
            isinstance(error, RevisionConflict)
            and "update changed" in str(error).lower()
        )
        detail = (
            "The draft changed. Start a Pulse update from the latest revision."
            if changed
            else "The update's sources or reporting period changed. Recheck them and start the update again."
        )
        expected.update(
            extraction_version=FAILED, output={**job.output, "detail": detail}
        )
        logger.warning(
            "Pulse snapshot rejected for run %s (%s)", job.run_id, type(error).__name__
        )
    except Exception as error:
        attempts = job.output["attempts"] + 1
        if not isinstance(error, (InputsChanged, DatabaseError)):
            logger.exception("Pulse snapshot capture failed for run %s", job.run_id)
        if attempts >= 5 and not isinstance(error, (InputsChanged, DatabaseError)):
            expected.update(
                extraction_version=FAILED,
                output={
                    **job.output,
                    "attempts": attempts,
                    "detail": "Pulse could not capture this update's evidence. Start a new update or contact support.",
                },
            )
        else:
            wait = min(300, 2 ** min(9, attempts))
            expected.update(
                output={**job.output, "attempts": attempts},
                created_at=timezone.now() + timedelta(seconds=wait),
            )
    return True


def run_once():
    """Process one due job. Busy jobs and delayed retries leave others eligible."""
    after = 0
    while True:
        jobs = list(
            _jobs()
            .filter(
                pk__gt=after, extraction_version=PENDING, created_at__lte=timezone.now()
            )
            .order_by("pk")[:16]
        )
        if not jobs:
            return False
        for job in jobs:
            if _attempt(job):
                return True
        after = jobs[-1].pk
