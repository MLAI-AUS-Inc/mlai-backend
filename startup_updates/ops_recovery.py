"""Compact operations on the Pulse scheduler's retry metadata."""

import json
from collections import Counter
from datetime import datetime, timedelta
from uuid import uuid4

from django.db import connection, models
from django.db.models import F, Func, Q, Value
from django.db.models.expressions import RawSQL
from django.utils import timezone

from content_factory.run_ownership import OWNER_RESULT_KEY
from startup_updates.execution import access_refusal, claim_execution, superseded
from startup_updates.run_queue import HOLD_KEY, MAX_AUTOMATIC_RETRIES
from startup_updates.services import OPEN_RUN_STATUSES, STARTUP_UPDATE_WORKFLOW
from workflow_runs.models import ContentFactoryRun


def recoverable_runs():
    return (
        ContentFactoryRun.objects.filter(workflow=STARTUP_UPDATE_WORKFLOW)
        .exclude(run_request__has_key=HOLD_KEY)
        .exclude(result__has_key=OWNER_RESULT_KEY)
        .filter(Q(status__in=OPEN_RUN_STATUSES) | Q(status="failed", resume_available=True))
    )


def pending_recoveries(rows):
    """Limit expanded projections to runs with actual pending retries."""
    # Skip permanently disabled or resolved entries in SQL. A large history of
    # stopped updates should not cause an HTTP admission call for each one.
    if connection.vendor == "postgresql":
        eligible = RawSQL(
            "jsonb_path_exists(result, %s::jsonpath)",
            ["$._valley_meta.dead_letters[*] ? ((!exists(@.retryable) || @.retryable != false)"
             " && (!exists(@.resolved) || @.resolved != true))"],
            output_field=models.BooleanField(),
        )
    else:
        eligible = RawSQL(
            """EXISTS (SELECT 1 FROM json_each(result, '$._valley_meta.dead_letters') AS candidate
                      WHERE candidate.type = 'object'
                      AND coalesce(json_extract(candidate.value, '$.retryable'), 1)
                      AND NOT coalesce(json_extract(candidate.value, '$.resolved'), 0))""",
            [], output_field=models.BooleanField(),
        )
    return rows.filter(eligible)


def dead_letter_page(rows, limit):
    """Project only stable IDs, including one lookahead row for the cursor."""
    rows = list(pending_recoveries(rows).values("id", "run_id")[:limit + 1])
    return {
        "view": "dead_letters",
        "count": min(limit, len(rows)),
        "runs": [{"run_id": row["run_id"]} for row in rows[:limit]],
        "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
    }


def preserve_scheduler_decisions(saved, incoming):
    """Retain server-owned retry history when a worker checkpoints an older copy."""
    meta = (saved or {}).get("_valley_meta") or {}
    letters = meta.get("dead_letters") or []
    # Unmanaged legacy runs keep their existing checkpoint contract.
    if "automatic_recovery_count" not in meta and not any(
        isinstance(letter, dict) and letter.get("ops_managed") for letter in letters
    ):
        return
    updated = dict(incoming.get("_valley_meta") or {})
    if "automatic_recovery_count" in meta:
        updated["automatic_recovery_count"] = meta["automatic_recovery_count"]
    # Workers append a letter on terminal failure. Match repeated failures by
    # occurrence so an identical new failure is still added to the history.
    def identity(letter):
        return str(letter.get("step_key", "")), str(letter.get("error", ""))

    existing = Counter(identity(letter) for letter in letters if isinstance(letter, dict))
    merged = list(letters)
    for letter in updated.get("dead_letters") or []:
        if isinstance(letter, dict):
            key = identity(letter)
            if existing[key]:
                existing[key] -= 1
                continue
            merged.append(letter)
    updated["dead_letters"] = merged
    incoming["_valley_meta"] = updated


def _write_letters(pk, letters, *, activity=True):
    # The row is locked. Update just this path in the database so a metadata
    # repair never pulls the run's evidence into Python or overwrites a checkpoint.
    if connection.vendor == "postgresql":
        from django.contrib.postgres.fields import ArrayField

        value = Func(F("result"), Value(["_valley_meta", "dead_letters"], output_field=ArrayField(models.TextField())),
                     Value(letters, output_field=models.JSONField()), function="jsonb_set")
    else:
        value = Func(F("result"), Value("$._valley_meta.dead_letters"),
                     Func(Value(json.dumps(letters)), function="json"), function="json_set")
    changes = {"result": value}
    if activity:
        changes["updated_at"] = timezone.now()
    ContentFactoryRun.objects.filter(pk=pk).update(**changes)


def retire_retries(letters, reason, now):
    """Resolve outstanding automatic work without touching the draft or run timestamps."""
    changed = False
    for item in letters:
        if not isinstance(item, dict) or item.get("resolved") or item.get("retryable") is False:
            continue
        item.pop("delivery_reservation", None)
        item.update(resolved=True, retryable=False, ops_managed=True,
                    resolution=reason, resolved_at=now.isoformat())
        changed = True
    return changed


def admit_dead_letter(run_id, max_replays, validate_binding, *, delivered=None):
    """Decide one retry while holding the row lock in the caller's transaction."""
    skip = {"enqueue": False, "step_key": ""}
    run = (recoverable_runs().select_for_update().only("id", "status", "run_id")
           .annotate(letters=F("result___valley_meta__dead_letters"),
                     used=F("result___valley_meta__automatic_recovery_count"))
           .filter(run_id=run_id).first())
    if run is None or not isinstance(run.letters, list):
        return skip

    if delivered is not None:
        for letter in run.letters:
            if not isinstance(letter, dict):
                continue
            reservation = letter.get("delivery_reservation")
            if isinstance(reservation, dict) and reservation.get("token") == delivered:
                letter.pop("delivery_reservation")
                letter["replay_count"] = reservation["count"]
                if reservation["count"] >= reservation["limit"]:
                    letter["retryable"] = False
                _write_letters(run.pk, run.letters)
                break
        return skip

    now = timezone.now()
    if run.status in {"failed", "blocked"}:
        reason = None
        if superseded(run):
            reason = "superseded"
        elif access_refusal(run):
            reason = "access_changed"
        elif int(run.used or 0) >= MAX_AUTOMATIC_RETRIES:
            reason = "budget_exhausted"
        if reason:
            if retire_retries(run.letters, reason, now):
                _write_letters(run.pk, run.letters, activity=False)
            return skip
    dirty = False
    due = None
    for letter in run.letters:
        if not isinstance(letter, dict) or not letter.get("retryable", True):
            continue
        error = str(letter.get("error", ""))
        if "context_length_exceeded" in error or "pulse_context_limit" in error:
            letter["retryable"] = False
            letter["ops_managed"] = True
            dirty = True
            continue
        if letter.get("resolved") or due is not None:
            continue
        try:
            retry_at = datetime.fromisoformat(str(letter.get("next_retry_at") or "").strip())
            count = int(letter.get("replay_count") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if timezone.is_aware(retry_at) and retry_at <= now:
            due = letter
            next_count = count + 1

    decision = {"enqueue": True, "step_key": str(due.get("step_key") or "unknown")[:120]} if due else skip
    if due is not None and run.status not in {"failed", "blocked"}:
        # Reserve until the next deadline. Only a broker acknowledgement
        # consumes the retry, including the last allowed attempt.
        token = uuid4().hex
        due["ops_managed"] = True
        due["delivery_reservation"] = {"token": token, "count": next_count, "limit": max_replays}
        due["next_retry_at"] = (now + timedelta(minutes=30)).isoformat()
        decision["delivery_token"] = token
        dirty = True
    if dirty:
        _write_letters(run.pk, run.letters)
    if due is None:
        return skip
    if run.status in {"failed", "blocked"}:
        # Use the same membership, pinned-revision and retry-budget checks as
        # the worker execution endpoint, only for a due terminal recovery.
        from django.http import Http404
        from rest_framework.exceptions import NotFound, PermissionDenied
        from startup_updates.revisions import RevisionConflict
        try:
            validate_binding(run)
        except (Http404, NotFound, PermissionDenied, RevisionConflict):
            if retire_retries(run.letters, "access_changed", now):
                _write_letters(run.pk, run.letters, activity=False)
            return skip
        claim_execution(run, owner="dead-letter-recovery", resume=True)
    return decision
