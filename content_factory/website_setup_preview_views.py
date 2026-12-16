"""Founder-scoped access to verified setup preview captures."""

from copy import copy
from datetime import timedelta
from hashlib import sha256
import json
import struct

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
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


def capture_rejection_scope(run):
    """Reconstruct the original candidate binding using the current server-owned ticket."""
    from .run_ownership import RunOwnershipConflict, WIRE_EXECUTION_KEY
    from .website_connections import scoped_run_contract

    control = _recovery_control(run)
    if control is None or run.status != "awaiting_approval" or not visual.recoverable(run):
        return None
    try:
        saved = scoped_run_contract(run)
    except (RunOwnershipConflict, WebsiteAuthorityError):
        return None
    source = saved.get("expected_source_sha")
    candidate = visual.candidate_head(run.result)
    execution = control.get(WIRE_EXECUTION_KEY, {}).get("execution_id", "")
    if (not visual._match(visual.SHA_PATTERN, source) or source == candidate
            or not isinstance(execution, str) or (control and not execution)
            or any(not isinstance(saved.get(key), str) or not saved[key]
                   for key in ("operation_id", "website_connection_id"))
            or any(type(saved.get(key)) is not int or saved[key] <= 0
                   for key in ("repository_id", "connection_generation", "operation_attempt"))):
        return None
    return {"run_id": run.run_id, "operation_id": saved["operation_id"], "execution_id": execution,
            "operation_attempt": saved["operation_attempt"],
            "website_connection_id": saved["website_connection_id"], "connection_generation": saved["connection_generation"],
            "repository_id": saved["repository_id"], "source_sha": source, "candidate_sha": candidate}


def _capture_rejection(run, payload):
    from .setup_delivery_contract import digest
    refusal = payload.get("capture_refusal") if isinstance(payload, dict) else None
    if not isinstance(refusal, dict) or refusal.get("response_class") != "proof_rejected":
        return None
    scope = capture_rejection_scope(run)
    if not scope or refusal.get("binding_sha256") != digest(scope):
        return None
    return {**scope, "response_class": "proof_rejected", "ended_at": timezone.now().isoformat()}


class WebsiteSetupPreviewRecoveryView(APIView):
    def post(self, request, run_id):
        context, run, error = _resolve_run(request, run_id)
        if error is not None:
            return error
        want_editor = isinstance(request.data, dict) and request.data.get("editor") is True
        return self.recover(context, run, user=request.user, want_editor=want_editor)

    @staticmethod
    def recover(context, run, *, user, want_editor=False):
        """Share owner, execution and source checks with the leased preparation worker."""
        from founder_tools.services import user_may_use_organization
        from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config
        from .website_connections import verify_repository_head

        run_id = run.run_id
        if not visual._match(visual.IDENTIFIER, run_id) or not user_may_use_organization(user, context.organization):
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
            return Response({"status": "preparing", **({"setupPreview": preview}
                if preview and preview.get("kind") == "exact" else {})}, status=202)
        record = visual.retained(payload)
        if (response.status_code != 200 or not isinstance(payload, dict) or payload.get("run_id") != run_id
                or record.get("kind") != "exact" or (want_editor and not visual.has_editor_assets(record))):
            error = Response({"detail": "The reviewed setup preview has changed or is still being prepared."},
                             status=409 if response.status_code == 409 else 502)
            # Never serialize a staff receipt into the public recovery response.
            if response.status_code == 409 and not want_editor:
                error.capture_rejection = _capture_rejection(run, payload)
            return error
        result = _save_recovery(run, context.organization, payload)
        return Response({"setupPreview": result}) if result and result.get("kind") == "exact" else Response(
            {"detail": "The reviewed setup preview changed during recovery."}, status=409)


# Match Content Factory's queue, capture and notification leases. The worker
# owns the capture. Polling never requeues it or extends this deadline.
CALLBACK_WINDOW = timedelta(minutes=5)
CAPTURE_WINDOW = timedelta(minutes=5 + 30) + CALLBACK_WINDOW
CAPTURE_CLAIM = "setup_capture_claim_v1"


def _reserve_capture(op, claim):
    """Persist the one attempt before transport, including across worker redelivery."""
    from .website_models import WebsiteConnectionOperation

    with transaction.atomic():
        query = WebsiteConnectionOperation.objects.select_for_update().filter(
            pk=op.pk, action="prepare", state="running", attempts=op.attempts, updated_at=op._claimed_at,
            generation=op.generation, connection__generation=op.generation, connection__state="connected",
        )
        if hasattr(op, "_claimed_goal_revision"):
            query = query.filter(receipt__goal__revision=op._claimed_goal_revision,
                                 connection__configuration_version=op.connection.configuration_version)
        current = query.first()
        if not current or current.payload.get(CAPTURE_CLAIM) != op.payload.get(CAPTURE_CLAIM):
            return False
        # Keep the original lease timestamp for _persist_prepare_claim.
        current.payload = {**current.payload, CAPTURE_CLAIM: claim}
        current.save(update_fields=["payload"])
        op.payload = {**op.payload, CAPTURE_CLAIM: claim}
    return True


def await_exact_setup(op, child, context, *, user, now):
    """Recover a saved setup drawing once without creating or approving another setup."""
    from .activation import mapping
    from .website_staff_fixing import enter
    from .website_verified_setup_publication import is_recovered

    result = mapping(child.result)
    setup = mapping(result.get("article_system_setup"))
    request = mapping(getattr(child, "run_request", None))
    status = setup.get("status") or result.get("setup_status") or result.get("status")
    if (child.workflow != "article_system_setup" or status not in ("design_preview_ready", "code_review_ready", "preview_ready")
            or not request.get("website_connection_id") or not visual.required(child)
            or not visual._awaits_owner(child) or is_recovered(child)
            or any(row.get(key) for row in (result, setup)
                   for key in ("pr_number", "pr_url", "draft_pr_number", "draft_pr_url", "merge_sha"))
            or result.get(visual.APPROVED)
            or visual.retained(result).get("kind") == "exact"):
        return False

    # Only the assigned child may consume the recovery slot. A native build
    # can still be mirroring its final images. Only the model-led reviewer
    # can reconstruct a retained candidate via the recovery endpoint.
    claim = mapping(op.payload.get(CAPTURE_CLAIM))
    first = claim.get("run") != child.run_id
    try:
        until = now + CALLBACK_WINDOW if first else parse_datetime(str(claim.get("until", "")))
    except (OverflowError, ValueError):
        until = None
    # A sparse mirror can precede the pinned candidate. Only an explicitly
    # unused slot can upgrade, inside the original callback window. Never
    # restart either clock or repeat transport after an ambiguous response.
    if first or (claim.get("attempted") is False and "result" not in claim
                 and until and timezone.is_aware(until) and now < until <= now + CALLBACK_WINDOW):
        eligible = (visual._model_led(result) and visual.recoverable(child)
                    and request["website_connection_id"] == str(op.connection_id)
                    and type(request.get("connection_generation")) is int
                    and request.get("connection_generation") == op.generation
                    and op.receipt.get("child_run_id") == child.run_id
                    and op.receipt.get("setup_run_id") in (None, "", child.run_id))
        if eligible:
            mirror_until = until
            until = mirror_until - CALLBACK_WINDOW + CAPTURE_WINDOW
            claim = {"run": child.run_id, "until": until.isoformat(), "attempted": True}
            if not _reserve_capture(op, claim):
                return None  # No dispatch or stale write after losing the lease.
            response = WebsiteSetupPreviewRecoveryView.recover(context, child, user=user)
            # An ordinary conflict can mean another capture is in progress.
            # Even confirmed refusals allow one window for a racing callback.
            rejection = mapping(getattr(response, "capture_rejection", None))
            if response.status_code == 409 and rejection:
                claim["result"] = rejection
                until = mirror_until
                claim["until"] = until.isoformat()
        elif first:
            claim = {"run": child.run_id, "until": until.isoformat(), "attempted": False}
            op.payload = {**op.payload, CAPTURE_CLAIM: claim}
    if until and timezone.is_aware(until) and now < until <= now + CAPTURE_WINDOW:
        op.state, op.next_attempt_at = "pending", min(now + timedelta(minutes=1), until)
        op.receipt.update(status="working", message="Preparing the website preview.", user_action=None)
    else:
        refusal = mapping(claim.get("result"))
        binding = capture_rejection_scope(child) if refusal.get("response_class") == "proof_rejected" else None
        rejected = bool(binding and claim.get("attempted") is True
                        and all(refusal.get(key) == value for key, value in binding.items()))
        enter(op, now=now, code="setup_preview_verification_required", step="verify", run_id=child.run_id,
              repair_receipt={"stop": "setup_capture_rejected" if rejected else "setup_capture_unconfirmed",
                              "rounds": int(claim.get("attempted") is True)})
    return True
