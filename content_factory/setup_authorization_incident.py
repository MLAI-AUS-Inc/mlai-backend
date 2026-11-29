"""Record a single failed authorization from the deployment operator's paired application logs."""

import hashlib
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from django.db import transaction
from django.utils.dateparse import parse_datetime

from .website_models import WebsiteConnectionOperation
from workflow_runs.models import ContentFactoryRun


INCIDENT = "setup_authorization_incident_v1"
LOG_LIMIT = 64 * 1024
_PATH = "/api/content-factory/connections/authorize"


def _require(condition):
    if not condition:
        raise ValueError("The capture must pair one Django authorization deadlock with its scoped HTTP 500.")


def parse_capture(raw):
    """Accept a bounded chronological excerpt from docker logs --timestamps on the backend web service."""
    _require(0 < len(raw) <= LOG_LIMIT)
    rows = []
    for line in raw.decode("utf-8").splitlines():
        timestamp, _, text = line.partition(" ")
        stamp = parse_datetime(timestamp)
        _require(stamp is not None and stamp.tzinfo is not None and (not rows or stamp >= rows[-1][0]))
        rows.append((stamp, text))
    _require(len(rows) > 2 and rows[-1][0] - rows[0][0] <= timedelta(seconds=1))
    messages = [text for _, text in rows]
    _require(messages[0].endswith(" - ERROR - Internal Server Error: " + _PATH))
    _require(sum("Internal Server Error:" in text for text in messages) == 1)
    _require(sum("request_complete " in text or "request_started " in text for text in messages) == 1)
    markers = [
        r"^psycopg\.errors\.DeadlockDetected: deadlock detected$",
        r'^  File "[^"]*/content_factory/website_views\.py", line \d+, in get$',
        r'^  File "[^"]*/content_factory/website_connections\.py", line \d+, in authority_guard$',
        r"^django\.db\.utils\.OperationalError: deadlock detected$",
    ]
    position = 0
    for pattern in markers:
        indices = [i for i, text in enumerate(messages) if re.fullmatch(pattern, text)]
        _require(len(indices) == 1 and indices[0] > position)
        position = indices[0]
    _require(any('in relation "content_factory_website_connection"' in t for t in messages))
    access = re.fullmatch(
        r"request_complete request_id=([\w-]{1,100}) worker_pid=\d+ method=GET path=(\S+) status=500 duration_ms=[\d.]+",
        messages[-1],
    )
    _require(access)
    uri = urlsplit(access[2])
    _require(not uri.scheme and not uri.netloc and uri.path == _PATH and not uri.fragment)
    query = parse_qs(uri.query, strict_parsing=True, max_num_fields=22)
    _require(all(len(values) == 1 for values in query.values()) and query.get("action") == ["read"])

    def field(name):
        _require(name in query)
        return query[name][0]

    def identifier(name):
        value = field(name)
        _require(str(UUID(value)) == value)
        return value

    def number(name, minimum):
        value = field(name)
        _require(re.fullmatch(r"\d{1,19}", value) and int(value) >= minimum)
        return int(value)

    source = field("expected_source_sha")
    _require(re.fullmatch(r"[0-9a-f]{40}", source))
    return {
        "version": 1,
        "run_id": identifier("run_id"),
        "connection_id": identifier("website_connection_id"),
        "connection_generation": number("connection_generation", 1),
        "repository_id": number("repository_id", 1),
        "operation_id": identifier("operation_id"),
        "operation_attempt": number("operation_attempt", 1),
        "deletion_epoch": number("deletion_epoch", 0),
        "source_sha": source,
        "domain": field("domain"),
        "github_repo": field("github_repo"),
        "http_status": 500,
        "sqlstate": "40P01",
        "at": rows[-1][0].isoformat(),
        "request_id": access[1],
        "capture_sha256": hashlib.sha256(raw).hexdigest(),
    }


def incident_scope(incident, op, run):
    request = run.run_request or {}
    return (
        incident.get("version") == 1
        and incident.get("http_status") == 500
        and incident.get("sqlstate") == "40P01"
        and run.workflow == "article_system_setup"
        and op.action == "workflow"
        and op.connection.organization_id == run.organization_id
        and op.generation == op.connection.generation
        and run.run_id == op.payload.get("run_id") == incident.get("run_id")
        and request.get("operation_id") == str(op.pk) == incident.get("operation_id")
        and request.get("operation_attempt") == op.payload.get("attempt") == incident.get("operation_attempt")
        and request.get("deletion_epoch")
        == op.payload.get("deletion_epoch")
        == incident.get("deletion_epoch")
        and request.get("website_connection_id") == str(op.connection_id) == incident.get("connection_id")
        and request.get("connection_generation") == op.generation == incident.get("connection_generation")
        and request.get("repository_id") == op.connection.repository_id == incident.get("repository_id")
        and request.get("expected_source_sha")
        == op.payload.get("expected_source_sha")
        == incident.get("source_sha")
        and request.get("domain") == run.domain == incident.get("domain")
        and request.get("github_repo") == op.connection.github_repo == incident.get("github_repo")
    )


def record(raw, *, apply):
    evidence = parse_capture(raw)
    with transaction.atomic():
        rows = WebsiteConnectionOperation.objects.select_related("connection")
        if apply:
            rows = rows.select_for_update(of=("self",))
        op = rows.get(pk=evidence["operation_id"])
        run = ContentFactoryRun.objects.get(
            run_id=evidence["run_id"], organization_id=op.connection.organization_id
        )
        at = parse_datetime(evidence["at"])
        if (
            not incident_scope(evidence, op, run)
            or not run.created_at <= at <= run.updated_at
            or run.status not in ("failed", "blocked")
            or run.current_step != "refresh_repo_auth"
            or (run.result or {}).get("error_code") != "CONNECTION_AUTHORIZATION_FAILED"
        ):
            raise ValueError("The capture does not identify this stopped setup and its original operation.")
        existing = (op.receipt or {}).get(INCIDENT)
        if existing and existing != evidence:
            raise ValueError("The workflow operation already has different incident evidence.")
        if apply and not existing:
            WebsiteConnectionOperation.objects.filter(pk=op.pk).update(
                receipt={**op.receipt, INCIDENT: evidence}
            )
    return {"run_id": evidence["run_id"], "sha256": evidence["capture_sha256"], "stored": apply}
