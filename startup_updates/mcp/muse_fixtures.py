"""Synthetic drafts for Muse's isolated test users. Never dispatch to live tool handlers."""
import hashlib
import json
from datetime import timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.utils.timezone import now
from rest_framework.exceptions import APIException, PermissionDenied, Throttled, ValidationError

from startup_updates.evidence_contract import content_hash, reporting_period
from .articles import TOOLS as ARTICLE_TOOLS, validate_input
from .private_article_text import shareable
from .private_drafts import TOOLS as PRIVATE_TOOLS
from .tools import (NARRATIVE_FIELDS, TOOLS as PULSE_TOOLS, WRITING_RULES, _activity_window,
                    month_date, validate_save)

_SCHEMAS = {item["name"]: item["inputSchema"] for item in PULSE_TOOLS + ARTICLE_TOOLS
            if item["name"] in PRIVATE_TOOLS}
_TTL = 24 * 60 * 60
_ZONE = ZoneInfo("Australia/Melbourne")
_STARTUP = "Synthetic Checklist Studio (test only)"
_TITLE = "Two flat whites and a shorter queue"
_SIMULATION = {"simulation": True, "willPublish": False,
               "notice": "Synthetic test data only. Drafts are temporary and have no live review or publishing link."}


def _identity(grant_id):
    if not isinstance(grant_id, str) or not grant_id.strip():
        raise PermissionDenied("A test connection is required.")
    digest = hashlib.sha256(grant_id.encode()).hexdigest()
    ids = hashlib.sha256(b"muse-fixtures:ids:" + grant_id.encode()).hexdigest()
    # Distinct IDs for each synthetic user and grant, independent of the live database.
    return "mlai-muse-drafts:v1:" + digest, str(UUID(ids[:32])), "test-" + ids[32:]


def _seed():
    prior = now().astimezone(_ZONE).date().replace(day=1) - timedelta(days=1)
    return {
        "drafts": [{"month": prior.isoformat()[:7], "updateId": _number(), "revisionId": _number(),
                    "narrative": {"summary": "Five fictional cafés tested the opening checklist."},
                    "updatedAt": now().isoformat()}],
        "article": {"revision": uuid4().hex, "updatedAt": now().isoformat(),
                    "fields": {"intro": "Two flat whites were waiting when the café opened.",
                               "body": "Our fictional café uses a short checklist to prepare the counter."}},
        "receipts": {},
    }


def _number():
    # Keep identifiers positive and exactly representable by JavaScript clients.
    return (uuid4().int >> 80) + 1


def _period(args):
    try:
        return reporting_period(month_date(args["month"]), _ZONE.key, as_of=now())
    except ValueError as exc:
        raise ValidationError("Use the current month or an earlier month.") from exc


def _draft(state, update_id):
    for row in state["drafts"]:
        if row["updateId"] == update_id:
            return row
    raise PermissionDenied("Choose a draft in this test startup.")


def _status(row):
    return {"updateId": row["updateId"], "revisionId": row["revisionId"], "month": row["month"],
            "status": "draft", "requiresReview": True, "revisionHash": content_hash(row["narrative"]),
            "provenance": "agent_supplied"}


def _read(state, name, args, run_id):
    if name == "get_startup_account":
        return {"startup": {"name": _STARTUP}, "connections": []}
    if name == "get_monthly_update_brief":
        period = _period(args)
        return {"startup": {"name": _STARTUP, "description": "Fictional checklists for café owners."},
                "month": args["month"], "reportingPeriod": period,
                "activityWindow": _activity_window(args.get("activityWindow"), period, now()),
                "sections": list(NARRATIVE_FIELDS), "instructions": list(WRITING_RULES),
                "existingDrafts": [{**_status(row), "title": f"Test update for {row['month']}",
                                    "updatedAt": row["updatedAt"]}
                                   for row in state["drafts"] if row["month"] == args["month"]][:20]}
    if name == "get_draft_status":
        return _status(_draft(state, args["updateId"]))
    article = state["article"]
    if name == "list_articles":
        return {"drafts": [{"runId": run_id, "title": _TITLE, "status": "completed",
                            "updatedAt": article["updatedAt"]}]}
    if name == "get_article_draft":
        fields = [{"id": key, "label": key.title(), "value": value, "required": True}
                  for key, value in article["fields"].items()]
        markdown = "\n\n".join(["# " + _TITLE, *article["fields"].values()])
        return {"runId": run_id, "revision": article["revision"], "fields": fields, "previewPending": False,
                "articleExport": {"status": "ready", "markdown": markdown}}
    raise ValidationError("Unknown test tool.")


def _save(state, args):
    try:
        validate_save(args)
    except (ValueError, OverflowError) as exc:
        raise ValidationError("Check the source dates and links.") from exc
    _period(args)
    if not args["narrative"]["summary"].strip():
        raise ValidationError("Provide a summary.")
    if "updateId" in args:
        row = _draft(state, args["updateId"])
        if row["month"] != args["month"] or row["revisionId"] != args.get("expectedRevision"):
            raise ValidationError("Read the latest test draft for this month before changing it.")
        state["drafts"].remove(row)
    else:
        if args.get("expectedRevision") is not None:
            raise ValidationError("Omit expectedRevision when creating a new test update.")
        row = {"month": args["month"], "updateId": _number(), "narrative": {}}
    row["narrative"].update(args["narrative"])
    for field in ("sources", "coverageNotes"):
        if field in args:
            row[field] = args[field]
    row.update(revisionId=_number(), updatedAt=now().isoformat())
    state["drafts"].insert(0, row)
    return _status(row)


def _revise(state, args):
    article = state["article"]
    if article["revision"] != args["expectedRevision"]:
        raise ValidationError("Read the latest test article before editing.")
    edits = {}
    for edit in args["textEdits"]:
        key = edit["fieldId"]
        if (key in edits or article["fields"].get(key) != edit["originalValue"]
                or not edit["value"].strip() or not all(shareable(value) for value in edit.values())):
            raise ValidationError("Use the current original text and a single text-only replacement per field.")
        edits[key] = edit["value"]
    article["fields"].update(edits)
    article.update(revision=uuid4().hex, updatedAt=now().isoformat())
    return {"runId": args["runId"], "revision": article["revision"], "previewPending": False,
            "pendingUpdate": False}


def _dispatch(key, name, args, run_id):
    state = cache.get(key)
    if state is None:
        state = _seed()
        if not cache.add(key, state, timeout=_TTL):
            state = cache.get(key)
            if state is None:
                raise APIException("Test drafts are temporarily unavailable.")
    if name not in ("save_narrative_draft", "revise_article_draft"):
        return _read(state, name, args, run_id)
    request_id = str(UUID(args["requestId"] if name == "save_narrative_draft" else args["idempotencyKey"]))
    fingerprint = content_hash(args)
    previous = state["receipts"].get(request_id)
    if previous:
        if previous["hash"] != fingerprint:
            raise ValidationError("This test request identifier was used with different inputs.")
        return {**previous["result"], "replayed": True}
    if len(state["receipts"]) >= 50:
        raise ValidationError("This test workspace is full. Start a fresh test connection.")
    result = _save(state, args) if name == "save_narrative_draft" else _revise(state, args)
    state["receipts"][request_id] = {"hash": fingerprint, "result": result}
    if len(json.dumps(state, ensure_ascii=False).encode()) > 512 * 1024:
        raise ValidationError("Reduce the amount of text saved in this test workspace.")
    cache.set(key, state, timeout=_TTL)
    if cache.get(key, {}).get("receipts", {}).get(request_id) != state["receipts"][request_id]:
        raise APIException("Could not confirm the test edit. Read the draft before retrying.")
    return {**result, "replayed": False}


def call(grant_id: str, name: str, arguments: dict):
    """Caller supplies an authenticated, scope-checked, actor-bound test grant."""
    key, company_id, run_id = _identity(grant_id)
    if not isinstance(name, str) or name not in _SCHEMAS:
        raise ValidationError("Use a supported private draft test tool.")
    validate_input(arguments, _SCHEMAS[name])
    if name == "list_startups":
        return {**_SIMULATION, "startups": [{"id": company_id, "name": _STARTUP}]}
    if arguments["companyId"] != company_id or arguments.get("runId", run_id) != run_id:
        raise PermissionDenied("Choose an item from this test startup.")
    if name in ("save_narrative_draft", "revise_article_draft"):
        # Across workers only one writer may check and advance a test revision at a time.
        lock, token = key + ":lock", uuid4().hex
        if not cache.add(lock, token, timeout=30):
            raise Throttled(wait=1)
        try:
            result = _dispatch(key, name, arguments, run_id)
        finally:
            if cache.get(lock) == token:
                cache.delete(lock)
    else:
        result = _dispatch(key, name, arguments, run_id)
    return {**_SIMULATION, "companyId": company_id, **result}
