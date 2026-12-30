"""Versioned GitHub commands and a strict compatibility boundary for older apps."""
from __future__ import annotations

from django.db import transaction

from founder_tools import idempotency
from organizations.models import Organization

from . import authority, connecting, destination, publishing, queue, repositories, trips
from .connecting import CantConnect

COMPANY = {"company_id", "companyId"}
LEGACY = {"repository", "folder", "address", "branch", "note"}
ENVELOPE = {"version", "requestId", "attemptId", "expectedTargetRevision", "action"}
CORRECTIONS = {"folder", "branch", "publicUrl", "note"}
FIELDS = {"correct": CORRECTIONS, "select": {"candidateId", *CORRECTIONS}, "recheck": set(),
          "stop_waiting": set(), "refresh_access": set(), "confirm_destination": {"directoryRevision"}}


def validated(data):
    action = data.get("action")
    if (type(data.get("version")) is not int or data["version"] != 1 or not isinstance(action, str)
            or action not in FIELDS or set(data) - COMPANY - ENVELOPE - FIELDS[action]
            or not idempotency.valid_key(data.get("requestId"))
            or not idempotency.valid_key(data.get("expectedTargetRevision"))
            or (data.get("attemptId") is not None and not idempotency.valid_key(data["attemptId"]))):
        raise CantConnect("Refresh Website before continuing.", 400)
    details = {k: data[k] for k in FIELDS[action] if k in data}
    if action == "select" and details.get("folder") is None:
        details.pop("folder", None)
    if (any(not isinstance(v, str) or (k != "folder" and not v.strip()) for k, v in details.items())
            or (action == "select" and not idempotency.valid_key(details.get("candidateId")))
            or (action == "confirm_destination" and not idempotency.valid_key(details.get("directoryRevision")))
            or (action in ("refresh_access", "stop_waiting") and not data.get("attemptId"))
            or (action == "correct" and not details)):
        raise CantConnect("Check your website choices.", 400)
    if "publicUrl" in details:
        details["address"] = details.pop("publicUrl")
    return action, details


def command(organization, user, company_id, data):
    authority.require_manager(organization, user, company_id)
    action, options = validated(data)
    if not authority.enabled() and action not in ("stop_waiting", "refresh_access"):
        raise CantConnect("Setup is paused. You can return to Website later.")
    scope = ("website_github_v1", organization.pk, company_id, user.pk)
    key, digest = data["requestId"], idempotency.request_sha256(data)
    result, _ = idempotency.begin(scope, key, digest)
    if result == idempotency.REPLAY:
        return 200
    if result != idempotency.NEW:
        raise CantConnect("This request is in progress or has changed. Refresh Website before continuing.")
    try:
        expected, attempt = data["expectedTargetRevision"], data.get("attemptId") or ""
        authority.assert_current(organization, expected)
        if action == "stop_waiting":
            trips.stop(organization, user, attempt, company_id)
        elif action == "refresh_access":
            repositories.refresh(organization, user, attempt, company_id)
        elif action == "select":
            candidate = options.pop("candidateId")
            connecting.validate(**options)
            repositories.choose(organization, user, candidate_id=candidate, attempt_id=attempt,
                                expected_revision=expected, company_id=company_id, **options)
        else:
            _correct(organization, user, company_id, action, options, expected, attempt)
    except Exception:
        idempotency.abandon(scope, key, digest)
        raise
    # Store a receipt, never a private representation or expiring URL.
    idempotency.finish(scope, key, digest, status=202, body={})
    from .connection_events import record
    record(action, organization=organization.pk, user=user.pk, attempt=attempt, target=expected)
    return 202


@transaction.atomic
def _correct(organization, user, company_id, action, options, expected, attempt):
    org = Organization.objects.select_for_update(no_key=True).get(pk=organization.pk)
    authority.require_manager(org, user, company_id)
    connection = publishing.connection_of(org)
    if not connection:
        raise CantConnect("Choose your project first.")
    queue.lock(connection.pk)
    connection.refresh_from_db()
    authority.assert_current(org, expected)
    if attempt and trips.current(org, user, company_id).get("attemptId") != attempt:
        raise CantConnect(trips.STALE)
    if action == "confirm_destination":
        destination.confirm(connection, user, options["directoryRevision"])
    else:
        connecting.press(connection, user, recheck=action == "recheck", **options)


def legacy(organization, user, company_id, data):
    """An unknown button, null, or typo can never fall through to a retry."""
    authority.require_manager(organization, user, company_id)
    fields = set(data) - COMPANY
    if fields - LEGACY or any(not isinstance(data[k], str) for k in fields):
        raise CantConnect("Update the app or refresh Website to continue.", 400)
    options = {k: data[k] for k in fields}
    repository = options.pop("repository", "")
    if any(k != "folder" and not data[k].strip() for k in fields):
        raise CantConnect("Check your website choices.", 400)
    if authority.protected(publishing.connection_of(organization)):
        raise CantConnect("Update the app to review your website before making changes.")
    connecting.validate(**options)
    if repository:
        repositories.choose(organization, user, repository, company_id=company_id, **options)
    else:
        _correct(organization, user, company_id, "legacy", options, "", "")
    return 202
