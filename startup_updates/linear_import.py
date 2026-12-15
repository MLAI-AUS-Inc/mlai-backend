"""Track Linear collection separately from authorisation and the last complete sync."""
from datetime import timedelta
from uuid import uuid4

import requests
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from integrations.models import ExternalServiceConnection
from integrations.services.source_accounts import account_choice_required, report_connection
from startup_updates.models import LinearProjectSelection
from startup_updates.revisions import RevisionConflict
from workflow_runs.models import ContentFactoryRun

KEY = "pulse_linear_import"
STOPPED = {"failed", "denied", "cancelled", "completed"}
WORKFLOW = "startup_monthly_update"


def marker(connection):
    """Return the latest private ownership record, never sent to clients."""
    return (connection.sync_cursor or {}).get(KEY) or {}


def describe(connection):
    """Summarise a worker lease without mutating an account on a status read."""
    if not connection or connection.status not in {"connected", "syncing"}:
        return {}
    row = marker(connection)
    if connection.status == "connected" and row.get("state") not in {"interrupted", "waiting"}:
        return {}
    state = row.get("state")
    now = timezone.now()
    due = parse_datetime(row["retryAt"]) if row.get("retryAt") else None
    if state == "interrupted":
        return {"importState": state, "canRetryImport": True}
    if row.get("manual"):
        waiting = bool(due and due > now)
        return {"importState": "rate_limited" if waiting else "interrupted",
                "canRetryImport": not waiting, "importRetryAt": row.get("retryAt")}
    run_id = row.get("run")
    if not run_id:
        # Legacy imports may have only per-project receipts. Never infer
        # abandonment from age alone or substitute another user's account.
        latest = LinearProjectSelection.objects.filter(connection=connection).order_by("-updated_at").values(
            "sync_cursor", "updated_at").first()
        if latest and abs((connection.updated_at - latest["updated_at"]).total_seconds()) < 5:
            run_id = (latest["sync_cursor"] or {}).get("startup_update_run_id")
    if run_id and run_id.startswith("startup-update-"):
        runs = ContentFactoryRun.objects.filter(organization_id=connection.organization_id, workflow=WORKFLOW,
            run_request__source_connection_pins__linear=connection.pk)
        owner = runs.filter(run_id=run_id).values("status", "updated_at").first()
        if owner and owner["status"] in STOPPED and not runs.exclude(status__in=STOPPED).exists():
            return {"importState": "interrupted", "canRetryImport": True}
        if owner and owner["status"] not in STOPPED:
            if due and due > now:
                return {"importState": "rate_limited", "importRetryAt": due.isoformat()}
            if owner["updated_at"] > now - timedelta(minutes=3):
                return {"importState": "importing", "importPollSeconds": 5}
    return {"importState": "unknown", "canRetryImport": False}


def record(connection, *, run_id, state, generation=None, manual=False, retry_after=None, scope=None):
    """Persist ownership under the caller's connection lock. Never advance last_synced_at."""
    cursor = dict(connection.sync_cursor or {})
    if state == "complete":
        cursor.pop(KEY, None)
    else:
        now = timezone.now()
        cursor[KEY] = {"run": run_id, "state": state, "generation": generation, "manual": manual,
                       "at": now.isoformat(), "scope": scope,
                       "retryAt": (now + timedelta(seconds=retry_after)).isoformat() if retry_after else None}
    if manual and state == "partial":
        cursor[KEY]["next"] = uuid4().hex
    connection.sync_cursor = cursor
    connection.save(update_fields=["sync_cursor", "updated_at"])


def interrupt(run):
    """Release only the stopped execution's own import. Retain partial project cursors."""
    pin = ((run.run_request or {}).get("source_connection_pins") or {}).get("linear")
    if not pin:
        return
    with transaction.atomic():
        account = ExternalServiceConnection.objects.select_for_update().filter(
            pk=pin, provider="linear", organization_id=run.organization_id, status="syncing").first()
        if account is None:
            return
        lease = marker(account)
        generation = ((run.result or {}).get("_pulse_execution") or {}).get("token")
        if lease.get("run") != run.run_id or lease.get("generation") != generation:
            return
        account.status = "connected"
        account.save(update_fields=["status", "updated_at"])
        record(account, run_id=run.run_id, state="interrupted", generation=generation, scope=lease.get("scope"))


def interrupted_page(account, *, run_id, generation=None, manual=False, scope=None):
    """A transport failure does not revoke credentials or advance the last good sync."""
    account.status = "connected"
    account.last_error = ""
    account.save(update_fields=["status", "last_error", "updated_at"])
    record(account, run_id=run_id, state="interrupted", generation=generation, manual=manual, scope=scope)


@transaction.atomic
def retry_page(*, user, organization, connection_id, continuation=None):
    """Collect a bounded page of the selected account only. Never restart a draft run."""
    from integrations.services.external_connectors import (
        ConnectorConfigurationError, ConnectorOAuthError, ConnectorRateLimitError, sync_linear_connection_page,
    )
    if not organization or type(connection_id) is not int or account_choice_required(user, organization, "linear"):
        raise ValidationError("Choose a Linear account first.")
    rows = ExternalServiceConnection.objects.select_for_update().filter(
        user=user, organization=organization, provider="linear").exclude(status="disconnected")
    account = report_connection(rows, user=user, organization=organization, provider="linear")
    if not account or account.pk != connection_id:
        raise RevisionConflict("The selected Linear account changed. Refresh your tools.")
    lease = marker(account)
    if not describe(account).get("canRetryImport") or ContentFactoryRun.objects.filter(
            organization=organization, workflow=WORKFLOW, run_request__source_connection_pins__linear=account.pk,
    ).exclude(status__in=STOPPED).exists():
        raise RevisionConflict("Linear is already in use or its status changed. Refresh your tools.")
    if continuation and (not lease.get("manual") or lease.get("next") != continuation):
        raise RevisionConflict("This import was replaced. Refresh your tools.")
    projects = sorted(LinearProjectSelection.objects.select_for_update().filter(connection=account, selected=True)
                      .values_list("linear_project_id", flat=True))
    if not projects:
        raise ValidationError("Choose Linear projects in Connections first.")
    same_scope = lease.get("manual") and lease.get("scope") == projects
    if continuation and not same_scope:
        raise RevisionConflict("Linear project selection changed. Review the selected projects.")
    run_id = lease["run"] if same_scope else "manual-pulse-" + uuid4().hex
    try:
        result = sync_linear_connection_page(account, run_id=run_id, project_ids=projects)
    except ConnectorRateLimitError as exc:
        record(account, run_id=run_id, state="waiting", manual=True, scope=projects,
               retry_after=max(1, int(exc.retry_after_seconds or 60)))
        return {"more": False, "state": "rate_limited"}
    except (ConnectorConfigurationError, ConnectorOAuthError):
        account.status = "error"
        account.save(update_fields=["status", "updated_at"])
        return {"more": False, "state": "needs_reauth"}
    except requests.RequestException:
        interrupted_page(account, run_id=run_id, manual=True, scope=projects)
        return {"more": False, "state": "interrupted"}
    more = bool(result.get("has_more"))
    record(account, run_id=run_id, state="partial" if more else "complete", manual=True, scope=projects)
    return {"more": more, "state": "partial" if more else "complete", "continuation": marker(account).get("next") if more else None}
