"""Founder-scoped access to verified setup preview captures."""

from copy import copy
from hashlib import sha256
import json
import struct

from django.db import transaction
from django.http import HttpResponse
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations import http_client
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from .website_contract import WebsiteAuthorityError
from . import website_setup_preview as visual


MAX_PNG_BYTES = 12 * 1024 * 1024
MAX_PNG_DIMENSION = 16384
MAX_MANIFEST_BYTES = 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _resolve_run(request, run_id):
    from .vibe_marketing_views import _resolve_context_or_response

    context, error = _resolve_context_or_response(request, require_domain=False)
    if error is not None:
        return None, None, error
    run = ContentFactoryRun.objects.filter(run_id=run_id, organization=context.organization).first()
    if not run or not visual._match(visual.IDENTIFIER, run_id):
        return None, None, Response({"detail": "Run not found."}, status=404)
    return context, run, None


def _verified_bytes(response, expected_digest, content_type, limit):
    if (response.status_code != 200
            or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != content_type):
        return None
    data = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if len(data) + len(chunk) > limit:
            return None
        data.extend(chunk)
    return bytes(data) if sha256(data).hexdigest() == expected_digest else None


def _png_bytes(response, expected_digest):
    data = _verified_bytes(response, expected_digest, "image/png", MAX_PNG_BYTES)
    if data is None:
        return None
    if (len(data) < 33 or not data.startswith(PNG_SIGNATURE) or data[8:16] != b"\x00\x00\x00\x0dIHDR"
            or not all(0 < size <= MAX_PNG_DIMENSION for size in struct.unpack(">II", data[16:24]))):
        return None
    return data


def _manifest_bytes(response, expected_digest):
    data = _verified_bytes(response, expected_digest, "application/json", MAX_MANIFEST_BYTES)
    if data is None:
        return None
    try:
        body = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if (not isinstance(body, dict) or type(body.get("version")) is not int or body["version"] != 1
            or not all(type(body.get(key)) is int and 0 < body[key] <= MAX_PNG_DIMENSION for key in ("width", "height"))
            or not isinstance(body.get("elements"), list)):
        return None
    return data


class WebsiteSetupPreviewAssetView(APIView):
    def get(self, request, run_id, revision, artifact_id):
        from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config

        context, run, error = _resolve_run(request, run_id)
        if error is not None:
            return error
        preview, _ = visual.visual_for(run, context.organization)
        selected = visual.artifact_for(preview, revision, artifact_id)
        if not selected:
            return Response({"detail": "Preview capture not found."}, status=404)
        remote = _content_factory_remote_config()
        if not remote["enabled"]:
            return Response({"detail": "The preview service is temporarily unavailable."}, status=503)
        url = f"{remote['base_url']}/api/runs/{run_id}/setup-preview/{revision}/{artifact_id}"
        content_type = selected.get("content_type", "image/png")
        decode = _manifest_bytes if content_type == "application/json" else _png_bytes
        try:
            with http_client.get(url, headers={**_content_factory_headers(), "Accept": content_type}, stream=True,
                                 allow_redirects=False, timeout=(3, 15)) as response:
                data = decode(response, selected["sha256"])
        except http_client.RequestException:
            data = None
        if data is None:
            return Response({"detail": "The preview capture is temporarily unavailable."}, status=502)
        # An in-flight asset read must not cross a revoked or replaced binding.
        run.refresh_from_db(fields=["result", "run_request", "status"])
        latest, _ = visual.visual_for(run, context.organization)
        if visual.artifact_for(latest, revision, artifact_id) != selected:
            return Response({"detail": "Preview capture not found."}, status=404)
        return HttpResponse(data, content_type=content_type, headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline", "Cross-Origin-Resource-Policy": "same-site"})


def _recovery_control(run):
    from .run_reconciliation import authoritative_run
    from .run_ownership import (WIRE_EXECUTION_KEY, WIRE_REQUEST_KEY, RunOwnershipConflict,
                                current_execution_ticket, owner_receipt, wire_identity)

    if not authoritative_run(run):
        return {}
    try:
        return {WIRE_REQUEST_KEY: wire_identity(owner_receipt(run)), WIRE_EXECUTION_KEY: current_execution_ticket(run)}
    except RunOwnershipConflict:
        return None


def _save_recovery(run, organization, payload):
    """Merge a preview-only observation without moving workflow or billing state."""
    with transaction.atomic():
        current_org = Organization.objects.select_for_update(no_key=True).get(pk=organization.pk)
        current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        expected = _recovery_control(run)
        if expected is None or not visual.recoverable(current) or expected != _recovery_control(current):
            return None
        result = visual.merge_preview(current.result, current.result, observation=payload, incoming=payload)
        candidate = copy(current)
        candidate.result = result
        record, _ = visual.visual_for(candidate, current_org)
        if not record or record["revision"] != visual.retained(payload).get("revision"):
            return None
        if current.result != result:
            current.result = result
            current.save(update_fields=["result"])
        return visual.founder_preview(current, current_org)


class WebsiteSetupPreviewRecoveryView(APIView):
    def post(self, request, run_id):
        from founder_tools.services import user_may_use_organization
        from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config
        from .website_connections import verify_repository_head

        context, run, error = _resolve_run(request, run_id)
        if error is not None:
            return error
        if not user_may_use_organization(request.user, context.organization):
            return Response({"detail": "Only the startup owner can recover this setup preview."}, status=403)
        site, saved = visual.bound_site(run, context.organization)
        source = saved.get("expected_source_sha") if site else None
        if not site or not visual.recoverable(run) or not visual._match(visual.SHA_PATTERN, source):
            return Response({"detail": "This setup is no longer waiting for a preview."}, status=409)
        control = _recovery_control(run)
        if control is None:
            return Response({"detail": "The setup execution could not be verified."}, status=409)
        try:
            verify_repository_head(site, source)
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)
        preview = visual.founder_preview(run, context.organization)
        want_editor = isinstance(request.data, dict) and request.data.get("editor") is True
        if want_editor and not (preview and preview.get("editor_available")):
            return Response({"detail": "This setup is not available for editing."}, status=409)
        if preview and preview["kind"] == "exact" and (not want_editor or visual.has_editor_assets(preview)):
            return Response({"setupPreview": preview})
        remote = _content_factory_remote_config()
        if not remote["enabled"]:
            return Response({"detail": "The preview service is temporarily unavailable."}, status=503)
        try:
            response = http_client.post(f"{remote['base_url']}/api/runs/{run_id}/setup-preview/recover",
                headers=_content_factory_headers(), json={**control, **({"editor": True} if want_editor else {})},
                allow_redirects=False, timeout=(3, 45))
            payload = response.json()
        except (http_client.RequestException, ValueError):
            return Response({"detail": "The preview service is temporarily unavailable."}, status=502)
        if response.status_code == 202 and isinstance(payload, dict) and payload.get("run_id") == run_id:
            preview = _save_recovery(run, context.organization, payload) if visual.retained(payload) else None
            return Response({"status": "preparing", **({"setupPreview": preview} if preview else {})}, status=202)
        record = visual.retained(payload)
        if (response.status_code != 200 or not isinstance(payload, dict) or payload.get("run_id") != run_id
                or not record or (want_editor and not visual.has_editor_assets(record))):
            return Response({"detail": "The reviewed setup preview has changed or is still being prepared."},
                status=409 if response.status_code == 409 else 502)
        result = _save_recovery(run, context.organization, payload)
        return Response({"setupPreview": result}) if result else Response(
            {"detail": "The reviewed setup preview changed during recovery."}, status=409)
