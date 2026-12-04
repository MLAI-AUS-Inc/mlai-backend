"""Bounded, immutable batches of ordered candidate decisions for a Pulse run."""

import base64
import hashlib
import json
import re
from io import BytesIO
from tempfile import SpooledTemporaryFile

from rest_framework.exceptions import UnsupportedMediaType, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from startup_updates.execution import validate_execution
from startup_updates.models import SourceExtractionReceipt
from startup_updates.revisions import RevisionConflict
from startup_updates.work_units import MAX_WORK_UNIT_BYTES, projected_run_authority

PROVIDER = "pulse_curation_v1"
PAGE_BYTES = 64 * 1024


def manifest(run):
    value = (run.result or {}).get("update_candidates")
    return (
        value if isinstance(value, dict) and value.get("version") == PROVIDER else None
    )


def _rows(run, plan):
    return SourceExtractionReceipt.objects.filter(
        organization_id=run.organization_id,
        run=run,
        provider=PROVIDER,
        source_id=run.run_id + ":" + plan,
    )


def _blocks(run, plan, pages):
    rows = (
        _rows(run, plan)
        .filter(fingerprint__lt=f"{pages:064x}")
        .order_by("fingerprint")
        .values_list("fingerprint", "output")
        .iterator(chunk_size=4)
    )
    seen = 0
    for index, (key, page) in enumerate(rows):
        if key != f"{index:064x}":
            raise RevisionConflict(
                "Candidate upload pages are incomplete or unordered."
            )
        seen += 1
        yield base64.b64decode(page["data"], validate=True)
    if seen != pages:
        raise RevisionConflict("Candidate upload is missing pages.")


EMPTY_CHAIN = bytes(32)
BUCKETS = ("approved", "maybe", "background", "excluded")


def _advance(previous, block):
    return hashlib.sha256(previous + block).digest()


def reviewed(candidate):
    item = candidate.copy()
    decision = str(item.get("include_decision") or "").lower()
    include = float(item.get("include_score") or 0)
    quality = float(item.get("evidence_quality_score") or 0)
    risk = float(item.get("sensitivity_risk_score") or 0)
    if (
        decision == "include"
        and include >= 0.80
        and quality >= 0.35
        and (risk < 0.80 or "private" in (item.get("target_audiences") or []))
    ):
        status, bucket = "auto_approved", "approved"
    elif decision == "maybe":
        status, bucket = "needs_review", "maybe"
    elif decision == "background":
        status, bucket = "background", "background"
    else:
        status, bucket = "excluded", "excluded"
    item["founder_status"] = item.get("founder_status") or status
    return item, bucket


def candidates(run, selection):
    digest = EMPTY_CHAIN
    count = 0
    with SpooledTemporaryFile(max_size=PAGE_BYTES) as record:
        for block in _blocks(run, selection["plan"], selection["pages"]):
            digest = _advance(digest, block)
            lines = block.split(b"\n")
            for index, piece in enumerate(lines):
                record.write(piece)
                if index == len(lines) - 1:
                    break
                record.seek(0)
                try:
                    item = json.load(record)
                    if not isinstance(item, dict):
                        raise ValueError
                    yield reviewed(item)[0] if selection["reviewed"] else item
                except (ValueError, UnicodeError, RecursionError) as exc:
                    raise ValidationError("Invalid JSON candidate in upload.") from exc
                record.seek(0)
                record.truncate()
                count += 1
        if (
            record.tell()
            or digest.hex() != selection["plan"]
            or count != selection["count"]
        ):
            raise RevisionConflict("Candidate upload does not match its complete plan.")


def _prepare_page(run, plan, index, data, encoded):
    rows = _rows(run, plan)
    if index == 0:
        chain, count, tail = EMPTY_CHAIN, 0, None
        buckets = dict.fromkeys(BUCKETS, 0)
    else:
        previous = (
            rows.filter(fingerprint=f"{index - 1:064x}")
            .values_list("output", flat=True)
            .first()
        )
        if previous is None or previous["size"] != PAGE_BYTES:
            raise RevisionConflict("Upload the complete previous candidate page first.")
        chain, count, tail = (
            bytes.fromhex(previous["chain"]),
            previous["count"],
            previous["tail"],
        )
        buckets = previous["buckets"].copy()
    source_ids = {"evidence_event_ids": [], "evidence_metric_ids": []}
    start = 0
    for stop in (i for i, value in enumerate(data) if value == 10):
        with SpooledTemporaryFile(max_size=PAGE_BYTES) as record:
            if tail:
                first, offset = tail
                prior = (
                    rows.filter(
                        fingerprint__gte=f"{first:064x}",
                        fingerprint__lt=f"{index:064x}",
                    )
                    .order_by("fingerprint")
                    .values_list("output", flat=True)
                    .iterator(chunk_size=4)
                )
                for page in prior:
                    record.write(base64.b64decode(page["data"], validate=True)[offset:])
                    offset = 0
                tail = None
            record.write(data[start:stop])
            record.seek(0)
            try:
                item = json.load(record)
                if not isinstance(item, dict):
                    raise ValueError
                _, bucket = reviewed(item)
            except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
                raise ValidationError("Invalid candidate decision.") from exc
            for field, source_key in (
                ("event_id", "evidence_event_ids"),
                ("metric_id", "evidence_metric_ids"),
            ):
                identifier = item.get(field)
                if type(identifier) is int and 0 < identifier < 2**63:
                    source_ids[source_key].append(identifier)
            buckets[bucket] += 1
            count += 1
        start = stop + 1
    if start < len(data) and tail is None:
        tail = [index, start]
    return {
        "data": encoded,
        "size": len(data),
        **{key: values for key, values in source_ids.items() if values},
        "count": count,
        "tail": tail,
        "buckets": buckets,
        "chain": _advance(chain, data).hex(),
    }


def upload(request, run_id):
    from integrations.services.external_connectors import ConnectorOAuthError
    from startup_updates.api_views import (
        _locked_pipeline_run_context,
        _slack_authority_error_response,
        _update_run_step,
    )

    if request.content_type.partition(";")[0].lower() != "application/json":
        raise UnsupportedMediaType(request.content_type)
    stream = request.stream
    raw = stream.read(MAX_WORK_UNIT_BYTES + 1) if stream else b""
    if len(raw) > MAX_WORK_UNIT_BYTES:
        raise ValidationError("Candidate pages must fit within 128 KiB.")
    try:
        data = JSONParser().parse(BytesIO(raw))
    except (RecursionError, OverflowError) as exc:
        raise ValidationError("Candidate page JSON is too deeply nested.") from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("plan"), str)
        or not re.fullmatch("[a-f0-9]{64}", data["plan"])
    ):
        raise ValidationError("Invalid candidate plan.")
    plan = data["plan"]
    page_write = set(data) == {"plan", "page", "data"}
    try:
        run, organization, _, _, _ = _locked_pipeline_run_context(
            run_id,
            request=request,
            load=projected_run_authority if page_write else None,
        )
    except ConnectorOAuthError as exc:
        return _slack_authority_error_response(exc)
    validate_execution(
        run, request.headers.get("X-Pulse-Execution-Token"), required=True
    )
    if organization.pk != run.organization_id:
        raise RevisionConflict("The run's startup does not match its source authority.")
    if run.status not in {"queued", "running"} or run.run_request.get("data_deleted"):
        raise RevisionConflict("This run no longer accepts candidate decisions.")
    if page_write:
        if (
            type(data["page"]) is not int
            or not 0 <= data["page"] < 2**63
            or not isinstance(data["data"], str)
        ):
            raise ValidationError("Invalid candidate page.")
        try:
            decoded = base64.b64decode(data["data"], validate=True)
        except (TypeError, ValueError) as exc:
            raise ValidationError("Invalid candidate page encoding.") from exc
        if not 0 < len(decoded) <= PAGE_BYTES:
            raise ValidationError("Invalid candidate page size.")
        page = data["page"]
        identity = dict(
            organization_id=run.organization_id,
            run=run,
            provider=PROVIDER,
            source_id=run.run_id + ":" + plan,
            fingerprint=f"{page:064x}",
        )
        previous = (
            SourceExtractionReceipt.objects.filter(**identity)
            .values_list("output", flat=True)
            .first()
        )
        if previous is not None:
            if previous["data"] != data["data"]:
                raise RevisionConflict(
                    "This candidate page was already committed with different content."
                )
        else:
            record = _prepare_page(run, plan, page, decoded, data["data"])
            SourceExtractionReceipt.objects.create(
                **identity, output=record, extraction_version="1"
            )
        return Response({"page": data["page"]})
    if set(data) != {"plan", "pages", "count"} or any(
        type(data[key]) is not int or not 0 <= data[key] < 2**63
        for key in ("pages", "count")
    ):
        raise ValidationError("Invalid candidate commit.")
    selection = {"version": PROVIDER, **data, "reviewed": False}
    existing = manifest(run)
    if existing and existing["plan"] == plan:
        if existing["count"] != data["count"] or existing["pages"] != data["pages"]:
            raise RevisionConflict("Candidate plan does not match its saved count.")
        return Response({"candidate_count": existing["count"]})
    if existing and existing["reviewed"]:
        raise RevisionConflict(
            "Reviewed candidate decisions have already been committed."
        )
    # Each page validated all newly completed decisions and extended its
    # predecessor's hash. Committing even a very large capture reads one row.
    if data["pages"]:
        last = (
            _rows(run, plan)
            .filter(fingerprint=f"{data['pages'] - 1:064x}")
            .values_list("output", flat=True)
            .first()
        )
        if (
            last is None
            or last["tail"] is not None
            or last["chain"] != plan
            or last["count"] != data["count"]
        ):
            raise RevisionConflict("Candidate upload does not match its complete plan.")
        selection["buckets"] = last["buckets"]
    elif plan == EMPTY_CHAIN.hex() and data["count"] == 0:
        selection["buckets"] = dict.fromkeys(BUCKETS, 0)
    else:
        raise RevisionConflict("Invalid empty candidate plan.")
    _update_run_step(run, step_key="candidate_curation")
    run.result = {**(run.result or {}), "update_candidates": selection}
    run.save(update_fields=["result", "updated_at"])
    return Response({"candidate_count": data["count"]})
