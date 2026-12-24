"""Company-owned article review facade over Content Factory's canonical draft."""
import hashlib
import json
import re
from copy import deepcopy
from uuid import UUID
from django.db import transaction
from django.utils import timezone
from urllib.parse import quote

from rest_framework.response import Response
from rest_framework.views import APIView

from . import vibe_marketing_views as views
from .article_export import article_export
from .founder_article_review_contract import scoped_review_response


def remote_review(run, *, payload=None, child_operation=False, include_content_files=False, preview_recovery=False):
    """Forward a scoped review operation without passing browser credentials.

    ``child_operation`` marks a payload carrying the separate operation that
    ``_review_dispatch_contract`` reserved for a comment revision. That fence
    belongs to the revision child, not to the source run, so it is checked
    without the source run's identity; the source keeps its own fence check.

    An article that is kept in founder_articles has no draft here any more, so
    an app that is too old for its page is told so.
    """
    if payload is not None:
        from .service_capabilities import require_writable
        require_writable()
    views.require_unlocked_remote_call()
    from founder_articles.runs import moved
    if (elsewhere := moved(run)) is not None:
        return Response(elsewhere, status=409)
    if payload is not None:
        original = views.scoped_run_contract(run)
        try:
            supplied = views.connection_contract(payload)
            binding = views.connection_contract(original)
            if supplied and any(binding.get(key) != value for key, value in supplied.items()):
                raise views.WebsiteAuthorityError("website_connection_changed", "The article belongs to a previous website connection.")
            owned_child = payload.get("child_dispatch_v1")
            if owned_child is not None:
                from .run_ownership import admitted_run_for_key, require_admission_identity, require_event_execution
                from .run_revision_child_admission import accept_revision_child_response
                child = admitted_run_for_key(owned_child.get("client_request_id")) if isinstance(owned_child, dict) else None
                if child is None or child.run_request.get("parent_run_id") != run.run_id:
                    from .website_contract import RunCommandConflict
                    raise RunCommandConflict("review_source_changed", "The saved review child changed.")
                require_admission_identity(child, owned_child)
                require_event_execution(child, owned_child)
                if binding:
                    with views.authority_guard(original, action="read"):
                        pass
                    with views.authority_guard(views.scoped_run_contract(child), action="read"):
                        pass
            elif binding or original.get("delivery_mode") != "content_only":
                guarded = {**original, **{key: payload[key] for key in (
                    "operation_id", "operation_attempt", "deletion_epoch",
                ) if key in payload}}
                if child_operation and guarded.get("operation_id") != original.get("operation_id"):
                    # A saved run request names the source run, whose stored
                    # operation differs from the child's by design. Checking
                    # the pair together always failed ("The operation identity
                    # changed.") once run requests carried run_id.
                    with views.authority_guard(original, action="read"):
                        pass
                    guarded = {key: value for key, value in guarded.items() if key not in {"run_id", "job_id"}}
                with views.authority_guard(guarded, action="read"):
                    pass
                if (binding and payload.get("action") == "refresh"
                        and run.status in {"failed", "blocked"}):
                    # Inspect before reserving: a completed/no-op refresh must
                    # not consume an attempt. Recheck the same revision remotely.
                    snapshot = remote_review(run)
                    if isinstance(snapshot, Response):
                        return snapshot
                    if not snapshot.get("previewPending") or not snapshot.get("refreshError"):
                        return snapshot
                    from .founder_review_commands import refresh_resume_required
                    resume_required = refresh_resume_required(run)
                    if resume_required is not None:
                        return resume_required
                    from .website_operations import advance_workflow_attempt
                    attempt = advance_workflow_attempt(run)
                    payload = {**payload, **attempt, "expectedRevision": snapshot["revision"]}
                payload = {**payload, **binding}
        except views.WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)
        except ValueError:
            return Response({"detail": "The saved review execution changed."}, status=409)
    config = views._content_factory_remote_config()
    if not config["enabled"]:
        return Response({"detail": "Article editing is temporarily unavailable."}, status=503)
    url = f"{config['base_url']}/api/runs/{quote(run.run_id, safe='')}/article-review"
    if payload is None:
        options = ([ "include_content_files=true" ] if include_content_files else []) + (
            ["preview_recovery=1"] if preview_recovery else [])
        if options:
            url += "?" + "&".join(options)
    if payload is not None:
        from .founder_review_commands import require_current_effect, ReviewCommandRefusal
        try:
            require_current_effect(run)
        except ReviewCommandRefusal:
            # No external request was made, so an image allocation can be
            # settled through the existing definite-rejection path.
            return Response({"detail": "The current article permission or execution changed."}, status=409)
    if payload is not None and payload.get("action") in {"editText","editTextBatch","applyUpdate","applyReview","chooseImage","undo","discardImage"}:
        from .article_preview_recovery import observed_edit
        observed_edit(run,payload.get("expectedRevision"))
    try:
        response = views.http_client.request(
            "GET" if payload is None else "POST", url,
            json=payload, headers=views._content_factory_headers(), timeout=(5, 30),
        )
        data = response.json()
    except (views.http_client.RequestException, ValueError):
        return Response({"detail": "Article editing could not connect. Your input has been kept; retry."}, status=502)
    if response.status_code not in (200, 202):
        data = data if isinstance(data, dict) else {}
        failure = {key: data[key] for key in ("code", "error_code", "reasonCode", "retryable", "next_action", "failure", "errors", "revision") if key in data}
        return Response({**failure, "detail": data.get("detail") or data.get("error") or "The article changed. Reload and try again."},
                        status=response.status_code if response.status_code in (400, 404, 409, 422, 503) else 502)
    if payload is not None and payload.get("child_dispatch_v1") is not None:
        try:
            accept_revision_child_response(child, data)
        except ValueError:
            return Response({"detail": "The review response identified a different child."}, status=409)
    return data


def normalize_review_update(data):
    """Validate the update batch without trusting caller-supplied comment bodies."""
    operation = data.get("operationId")
    revision = data.get("expectedRevision")
    if not isinstance(operation, str) or not re.fullmatch(r"[\w-]{8,100}", operation):
        raise ValueError("A stable update identity is required.")
    if not isinstance(revision, str) or not revision or len(revision) > 200:
        raise ValueError("Reload this draft before applying changes.")
    edits = data.get("textEdits", data.get("edits", []))
    comment_ids = data.get("commentIds", [])
    restored = data.get("restoredSentences", [])
    if not isinstance(restored, list) or len(restored) > 50 or any(not isinstance(item, str) or not item.strip() or len(item) > 4000 for item in restored):
        raise ValueError("Choose at most 50 removed sentences to restore.")
    restored = list(dict.fromkeys(item.strip() for item in restored))
    if not isinstance(edits, list) or len(edits) > 300:
        raise ValueError("Use a text edit list with at most 300 fields.")
    if not isinstance(comment_ids, list) or len(comment_ids) > 100:
        raise ValueError("Use a comment list with at most 100 comments.")
    clean_edits = []
    fields = set()
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("Every text edit must identify a field and its text.")
        field_id = edit.get("fieldId")
        value = edit.get("value")
        original = edit.get("originalValue")
        if not isinstance(field_id, str) or not field_id or len(field_id) > 255 or field_id in fields:
            raise ValueError("Every text edit must identify a different field.")
        if any(not isinstance(text, str) or len(text) > 100000 for text in (value, original)):
            raise ValueError("Text and its original value must be strings of at most 100,000 characters.")
        fields.add(field_id)
        clean_edits.append({"fieldId": field_id, "value": value, "originalValue": original})
    try:
        ids = [str(UUID(item)) for item in comment_ids if isinstance(item, str)]
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Choose valid saved comments before applying changes.") from exc
    if len(ids) != len(comment_ids) or len(set(ids)) != len(ids):
        raise ValueError("Choose each saved comment once before applying changes.")
    if not clean_edits and not ids and not restored:
        raise ValueError("Add a comment or edit some text before updating.")
    return {"action": "applyUpdate", "operationId": operation,
            "expectedRevision": revision, "textEdits": clean_edits, "commentIds": ids,
            **({"restoredSentences": restored} if restored else {})}



def _fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()



def _review_update_comment(run, comment):
    """Match the comment representation used in an update's immutable request digest."""
    if run.workflow == "article_system_setup":
        data = views._article_system_remote_comment_payload(comment)
    else:
        data = views._remote_comment_payload(comment, run=run)
    data.setdefault("component_id", comment.component_id)
    data.setdefault("component_type", comment.component_type)
    return data


def _claim_comments(run, payload):
    """Freeze only this run's selected comments while a stable batch is submitted."""
    ids = payload["commentIds"]
    if not ids:
        return [], [], None
    operation = payload["operationId"]
    with transaction.atomic():
        comments = list(views.VibeMarketingComponentComment.objects.select_for_update().filter(
            run=run, id__in=ids,
        ).order_by("created_at", "id"))
        if {str(comment.id) for comment in comments} != set(ids):
            return [], [], Response({"detail": "A selected comment no longer belongs to this draft."}, status=409)
        if any(not str(comment.body or "").strip() or not (
            comment.status == views.VibeMarketingComponentCommentStatus.DRAFT
            or (comment.status == views.VibeMarketingComponentCommentStatus.SUBMITTED
                and comment.batch_id == operation)
        ) for comment in comments):
            return [], [], Response({"detail": "Comments changed or were already submitted. Reload before updating."}, status=409)
        claimed = [comment.id for comment in comments
                   if comment.status == views.VibeMarketingComponentCommentStatus.DRAFT]
        if claimed:
            views.VibeMarketingComponentComment.objects.filter(
                run=run, id__in=claimed, status=views.VibeMarketingComponentCommentStatus.DRAFT,
            ).update(status=views.VibeMarketingComponentCommentStatus.SUBMITTED,
                     batch_id=operation, updated_at=views.timezone.now())
    return comments, claimed, None



def _revision_authorization(request, context, run, payload):
    """Preserve the existing AI revision gates; direct text changes need no AI."""
    if not payload["commentIds"] and not payload.get("restoredSentences"):
        return None
    if run.workflow == "article_system_setup":
        error, balance = views._require_roo_points_for_ai_agent(
            request.user, domain=context.organization.domain, action="article_system_revision",
        )
        if error is not None:
            return error
        views._mark_roo_points_gate_authorized(
            payload, domain=context.organization.domain, action="article_system_revision",
            current_balance=balance,
        )
        return None
    error = views._setup_blocked_response_for_generation(
        context, views._get_config(context.organization), run=run,
    )
    if error is not None:
        return error
    editorial, error = views._revision_editorial_payload_from_run(context=context, run=run)
    if error is not None:
        return error
    error = views._reuse_roo_points_authorization_for_article_job(
        run=run, payload=editorial, domain=context.organization.domain,
        failure_detail="The original article payment could not be verified.",
    )
    if error is not None:
        return error
    payload.update(editorial)
    return None



def _keeps_review_source_clock(run, entry):
    from .run_ownership import admission_enabled, owner_receipt
    return (owner_receipt(run) is not None
        or isinstance(entry.get("dispatchContract"), dict) and "child_dispatch_v1" in entry["dispatchContract"]
        or admission_enabled() and (run.workflow in {"article_system_setup", "scaffold_articles"} or bool(entry.get("remoteComments"))))


def _record_update_result(run, operation, entry, feedback=None):
    """Merge one dispatch outcome into fresh metadata without erasing callbacks."""
    with transaction.atomic():
        fresh = views.ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        result = dict(fresh.result or {})
        updates = dict(result.get("article_review_updates") or {})
        previous = updates.get(operation) or {}
        if previous.get("requestHash") and previous["requestHash"] != entry["requestHash"]:
            return Response({"detail": "This update identity was used for different changes."}, status=409)
        # An uncertain retry must not downgrade a dispatch already acknowledged
        # by another request or callback.
        if previous.get("status") == "accepted" and entry["status"] != "accepted":
            entry = previous
        else:
            if "remoteComments" in previous:
                entry = {**entry, "remoteComments": previous["remoteComments"]}
            if not previous:
                entry = {**entry, "previousFeedbackBatch": result.get("component_feedback_latest_batch")}
        updates[operation] = {**previous, **entry}
        result["article_review_updates"] = updates
        if feedback is not None:
            current = result.get("component_feedback_latest_batch") or {}
            if current.get("id") == operation and (previous or current.get("status") != "failed"):
                feedback = {**feedback, **current,
                            "revisionRunId": current.get("revisionRunId") or feedback.get("revisionRunId")}
                if current.get("status") == "submitted" and entry["status"] == "accepted":
                    feedback["status"] = "running"
            if not previous or not current or current.get("id") == operation:
                result["component_feedback_latest_batch"] = feedback
        fresh.result = result
        if _keeps_review_source_clock(fresh, {**previous, **entry}):
            views.ContentFactoryRun.objects.filter(pk=fresh.pk).update(result=result)
        else:
            fresh.save(update_fields=["result", "updated_at"])
        run.result = result
    return None



def _revert_update_submission(run, operation, request_hash, comment_ids):
    """Discard only a definitely rejected submission, preserving concurrent acknowledgments."""
    with transaction.atomic():
        fresh = views.ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        result = dict(fresh.result or {})
        updates = dict(result.get("article_review_updates") or {})
        entry = updates.get(operation) or {}
        if entry.get("requestHash") != request_hash or entry.get("status") == "accepted":
            return False
        updates.pop(operation, None)
        if updates:
            result["article_review_updates"] = updates
        else:
            result.pop("article_review_updates", None)
        batch = result.get("component_feedback_latest_batch") or {}
        if batch.get("id") == operation and batch.get("status") == "submitted":
            previous = entry.get("previousFeedbackBatch") or {}
            if previous and previous.get("id") != operation and (
                    fresh.workflow != "article_system_setup" or previous.get("status") in {"submitted", "running"}):
                result["component_feedback_latest_batch"] = previous
            elif fresh.workflow == "article_system_setup":
                result["component_feedback_latest_batch"] = {**batch, "status": "failed", "revisionRunId": None}
            else:
                result.pop("component_feedback_latest_batch", None)
        fresh.result = result
        if _keeps_review_source_clock(fresh, entry):
            views.ContentFactoryRun.objects.filter(pk=fresh.pk).update(result=result)
        else:
            fresh.save(update_fields=["result", "updated_at"])
        run.result = result
        if comment_ids:
            views.VibeMarketingComponentComment.objects.filter(
                run=run, id__in=comment_ids, status=views.VibeMarketingComponentCommentStatus.SUBMITTED,
                batch_id=operation,
            ).update(status=views.VibeMarketingComponentCommentStatus.DRAFT, batch_id="", updated_at=timezone.now())
    return True



def _review_dispatch_contract(run, payload, *, user=None):
    """Reserve fresh review work under the source's original website consent."""
    original = views.scoped_run_contract(run)
    from .run_ownership import owner_receipt, RunOwnershipConflict, WIRE_REQUEST_KEY, WIRE_EXECUTION_KEY, BUDGET_KEY
    from .run_revision_child_admission import prepare_review_update_child
    try:
        child = prepare_review_update_child(run=run, user=user, payload=payload, snapshot=lambda: remote_review(run))
        from .website_contract import CONNECTION_FIELDS
        from .website_operations import OPERATION_FIELDS
        if child is not None or owner_receipt(run) is not None:
            return {key: deepcopy(payload[key]) for key in (*CONNECTION_FIELDS, *OPERATION_FIELDS,
            WIRE_REQUEST_KEY, WIRE_EXECUTION_KEY, BUDGET_KEY, "child_dispatch_v1", "expected_source_sha",
            "reviewed_source_ref", "reviewed_revision", "requested_run_id", "branch", "app_root",
            "configuration_revision", "setup_review_candidate_v1") if key in payload}
    except views.WebsiteAuthorityError as exc:
        return Response(exc.as_dict(), status=exc.status)
    except RunOwnershipConflict:
        return Response({"detail": "The saved review update or current startup permission changed."}, status=409)
    try:
        binding = views.connection_contract(original)
        if not binding and original.get("delivery_mode") == "content_only":
            return {}
        if run.workflow != "article_system_setup" and not payload.get("commentIds") and not payload.get("restoredSentences"):
            # Deterministic edits remain on this article's existing run. Only
            # a child revision may acquire a separate immutable operation.
            return {**binding, **{key: original[key] for key in (
                "operation_id", "operation_attempt", "deletion_epoch", "client_request_id",
            ) if key in original}}
        from .website_setup_preview import has_editor_assets, retained
        from .run_revision_child_admission import _bind_setup_edit, _verified_setup_edit
        setup_edit = None
        if run.workflow == "article_system_setup" and has_editor_assets(retained(run.result)):
            snapshot = remote_review(run)
            if isinstance(snapshot, Response):
                return snapshot
            setup_edit = _verified_setup_edit(run, snapshot, payload["expectedRevision"])
            if setup_edit is None or setup_edit["default_sha"] != original.get("expected_source_sha"):
                raise RunOwnershipConflict("The verified setup source changed.")
        with views.authority_guard(original, action="read") as website:
            from .website_operations import reserve_workflow_operation, OPERATION_FIELDS
            reservation = {**binding, "domain": run.domain, "github_repo": run.github_repo,
                "client_request_id": "review-" + payload["operationId"], "source_run_id": run.run_id,
                "textEdits": payload["textEdits"], "comments": payload["comments"]}
            if setup_edit:
                reservation.update(expected_source_sha=setup_edit["default_sha"], setup_review_candidate_v1=setup_edit)
            operation = reserve_workflow_operation(website, workflow="article_system_setup" if run.workflow == "article_system_setup"
                                                  else "article_revision", payload=reservation)
            if setup_edit:
                parent = views.ContentFactoryRun.objects.select_for_update().get(pk=run.pk, organization_id=website.organization_id)
                _bind_setup_edit(operation, website, parent, setup_edit, legacy_batch=payload["operationId"])
                return {**binding, **{key: reservation[key] for key in OPERATION_FIELDS},
                        "client_request_id": reservation["client_request_id"], "expected_source_sha": setup_edit["default_sha"],
                        "branch": website.branch, "app_root": website.app_root,
                        "configuration_revision": website.configuration_version, "setup_review_candidate_v1": setup_edit}
            # Content Factory admits an article revision child only under its
            # source's exact reviewed commit; setup children pin current source.
            source = ({"expected_source_sha": original["expected_source_sha"]}
                      if run.workflow != "article_system_setup" and original.get("expected_source_sha") else {})
            return {**binding, **source, "client_request_id": reservation["client_request_id"],
                    **{key: reservation[key] for key in OPERATION_FIELDS}}
    except views.WebsiteAuthorityError as exc:
        return Response(exc.as_dict(), status=exc.status)
    except RunOwnershipConflict:
        return Response({"detail": "Reload the current verified setup preview before updating it."}, status=409)


def apply_article_review_update(*, user, context, run, data, portable_text_batch=False):
    """Apply the same exact-revision update from an owned HTTP or MCP command."""
    from .commands import ContentCommand
    command = ContentCommand(user=user, data=data)
    try:
        payload = normalize_review_update(data)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=400)
    request_hash = _fingerprint({key: value for key, value in payload.items() if key != "expectedRevision"})
    updates = (run.result or {}).get("article_review_updates") or {}
    existing = updates.get(payload["operationId"]) or {}
    if existing.get("requestHash") and existing["requestHash"] != request_hash:
        return Response({"detail": "This update identity was used for different changes."}, status=409)
    if existing.get("status") == "accepted":
        result = remote_review(run)
        if isinstance(result, Response):
            return result
        return Response({**result, "revisionRunId": existing.get("revisionRunId")})
    if portable_text_batch:
        from .founder_draft_views import copy_without_preview_enabled, is_delivered_content_only
        if (not copy_without_preview_enabled() or run.status != "completed" or not is_delivered_content_only(run)
                or payload["commentIds"] or payload.get("restoredSentences")):
            return Response({"detail": "Only saved portable draft text can be edited here."}, status=409)
        if len(payload["textEdits"]) > 20 or sum(len(edit["value"]) for edit in payload["textEdits"]) > 100000:
            return Response({"detail": "Use at most 20 fields and 100,000 characters while the preview is pending."},
                            status=400)
    batch = (run.result or {}).get("component_feedback_latest_batch") or {}
    if (run.workflow == "article_system_setup" and batch.get("sourceRunId") == run.run_id
            and batch.get("id") != payload["operationId"] and batch.get("revisionRunId")):
        return Response({"detail": "This preview has a newer update. Open the update or recover its saved feedback."}, status=409)
    latest = views._latest_review_ready_component_revision(run, context)
    if latest is not None:
        return Response({"detail": "A newer draft is ready. Open it before editing.",
                         "latestRunId": latest.run_id}, status=409)
    error = _revision_authorization(command, context, run, payload)
    if error is not None:
        return error
    from .run_revision_child_admission import require_revision_requester, checked_review_child
    from .run_ownership import RunOwnershipConflict
    try:
        require_revision_requester(run, command.user, setup=run.workflow == "article_system_setup")
    except RunOwnershipConflict:
        return Response({"detail": "The current startup reviewer permission changed."}, status=409)
    comments, claimed, error = _claim_comments(run, payload)
    if error is not None:
        return error
    remote_payload = {**payload, "source_run_id": run.run_id,
                      "feedback_batch_id": payload["operationId"],
                      "request_source": "founder_tools_review_update"}
    remote_payload["comments"] = [_review_update_comment(run, comment) for comment in comments]
    remote_payload["comments"].extend({
        "comment_id": f"{payload['operationId']}-restore-{index}", "component_id": "article",
        "component_type": "article_body", "component_label": "Removed sentence",
        "body": f"Restore sentence: {sentence}; recheck authoritative sources and safety before acceptance.",
        "requested_action": "restore_sentence", "context": {"restoredSentence": sentence},
    } for index, sentence in enumerate(payload.get("restoredSentences", [])))
    submission = {"requestHash": request_hash, "status": "submitted", "revisionRunId": None,
                  "commentIds": payload["commentIds"], "remoteComments": deepcopy(remote_payload["comments"]),
                  "recordedAt": views.timezone.now().isoformat()}
    track_feedback = run.workflow == "article_system_setup" or bool(comments or payload.get("restoredSentences"))
    feedback = {"id": payload["operationId"], "sourceRunId": run.run_id,
                "revisionRunId": None, "status": "submitted"} if track_feedback else None
    error = _record_update_result(run, payload["operationId"], submission, feedback)
    if error is not None:
        return error
    recorded = run.result["article_review_updates"][payload["operationId"]]
    if recorded["status"] == "accepted":
        result = remote_review(run)
        return result if isinstance(result, Response) else Response({**result, "revisionRunId": recorded.get("revisionRunId")})
    # A fast callback can add outcome context to saved rows. Replay the
    # original wire comment payload, never a newly serialized retry.
    remote_payload["comments"] = deepcopy(recorded["remoteComments"])
    contract = recorded.get("dispatchContract")
    if contract is None:
        contract = _review_dispatch_contract(run, remote_payload, user=command.user)
        if isinstance(contract, Response):
            _revert_update_submission(run, payload["operationId"], request_hash, payload["commentIds"])
            return contract
        if contract:
            error = _record_update_result(run, payload["operationId"], {**submission, "dispatchContract": contract}, feedback)
            if error is not None:
                return error
    remote_payload.update(contract)
    if remote_payload.get("child_dispatch_v1"):
        try:
            checked_review_child(run=run, user=command.user, payload=remote_payload)
        except RunOwnershipConflict:
            if not existing:
                _revert_update_submission(run, payload["operationId"], request_hash, payload["commentIds"])
            return Response({"detail": "The saved review command or current requester changed."}, status=409)
    child_operation = bool(contract.get("operation_id")) and (
        contract.get("operation_id") != views.scoped_run_contract(run).get("operation_id"))
    if claimed and run.workflow != "article_system_setup":
        # The worker can start as soon as dispatch is accepted. Create its
        # learning candidates first, once, as the existing comments path does.
        views._create_editorial_feedback_candidates(
            organization=context.organization, run=run, comments=comments,
            batch_id=payload["operationId"],
        )
    if portable_text_batch:
        # Keep the full originalValue batch in the receipt hash. The worker's
        # direct editor checks the revision digest (fields and protections)
        # under its run lock and refuses writes while actually rebuilding.
        if child_operation or remote_payload.get("child_dispatch_v1") or remote_payload["comments"]:
            _revert_update_submission(run, payload["operationId"], request_hash, payload["commentIds"])
            return Response({"detail": "A portable edit cannot start a revision."}, status=409)
        remote_payload = {**contract, "action": "editTextBatch", "operationId": payload["operationId"],
                          "expectedRevision": payload["expectedRevision"],
                          "edits": [{"fieldId": edit["fieldId"], "value": edit["value"]}
                                    for edit in payload["textEdits"]]}
    result = remote_review(run, payload=remote_payload, child_operation=child_operation)
    definitive_rejection = isinstance(result, Response) and result.status_code in {400, 404, 409, 422}
    if definitive_rejection:
        _revert_update_submission(run, payload["operationId"], request_hash, payload["commentIds"])
        return result
    accepted = not isinstance(result, Response)
    revision_id = (result.get("revisionRunId") or result.get("newRunId")) if accepted else None
    entry = {"requestHash": request_hash,
        "status": "accepted" if accepted else "submitted", "revisionRunId": revision_id,
        "commentIds": payload["commentIds"], "recordedAt": views.timezone.now().isoformat()}
    feedback = {"id": payload["operationId"], "sourceRunId": run.run_id,
                "revisionRunId": revision_id, "status": "running" if accepted else "submitted"} if track_feedback else None
    if accepted and revision_id and revision_id != run.run_id and "child_dispatch_v1" not in contract:
        from .portable_drafts import PORTABLE_CONSENT, original_portable_run
        child = views._create_local_run(
            workflow="article_system_setup" if run.workflow == "article_system_setup" else "article_revision",
            domain=context.organization.domain, github_repo=run.github_repo or "",
            actor_id=views.founder_actor_id_for_user(command.user),
            payload={**remote_payload, **(PORTABLE_CONSENT if original_portable_run(run) else {})},
            remote_data={"run_id": revision_id, "status": "queued"},
            preserve_existing=True,
        )
        if contract.get("operation_id"):
            from .website_models import WebsiteConnectionOperation
            from .website_operations import bind_operation_run
            operation = WebsiteConnectionOperation.objects.get(pk=contract["operation_id"])
            bind_operation_run(operation, child)
    error = _record_update_result(run, payload["operationId"], entry, feedback)
    if error is not None:
        return error
    return result if isinstance(result, Response) else Response(result, status=202 if result.get("previewPending") else 200)


class VibeMarketingArticleReviewView(views.VibeMarketingRunCommentsMixin, APIView):
    allows_setup_review_updates = True
    allows_accepted_update_retries = True
    """Read or edit the canonical article using the existing ownership boundary."""

    def finalize_response(self, request, response, *args, **kwargs):
        # The old canonical clients validate a closed schema, including command replays.
        from .founder_article_review_contract import project_draft_findings
        data = getattr(response, "data", None)
        if isinstance(data, dict):
            opted_in = request.query_params.get("draft_review_findings") == "1"
            project_draft_findings(data, opted_in=opted_in)
            data.pop("previewRecoverySupported", None)
            data.pop("previewRecovery", None)
            projection = getattr(request, "_article_preview_recovery", None)
            if isinstance(projection, dict) and request.query_params.get("preview_recovery") == "1":
                data["previewRecovery"] = projection
            canonical = data.get("articleReview")
            if isinstance(canonical, dict):
                project_draft_findings(canonical.get("review"), opted_in=opted_in)
                if isinstance(canonical.get("review"),dict):
                    canonical["review"].pop("previewRecovery",None)
                    canonical["review"].pop("previewRecoverySupported",None)
                if isinstance(projection,dict) and projection["state"] != "site_ready":
                    canonical["access"]["canApprove"] = False
        return super().finalize_response(request, response, *args, **kwargs)

    def get(self, request, run_id):
        context, run, error = self._resolve_run(request, run_id)
        if error is not None:
            return error
        opted_in = getattr(request,"query_params",{}).get("preview_recovery") == "1" and run.workflow in views.ARTICLE_WORKFLOWS
        started = timezone.now()
        result = remote_review(run, preview_recovery=True) if opted_in else remote_review(run)
        if isinstance(result, Response):
            return scoped_review_response(result, context=context, run=run, user=request.user)
        if run.workflow == "article_system_setup":
            return scoped_review_response(Response({**result, "componentFeedback": views._component_feedback_from_run(run, review_snapshot=result)},
                headers={"Cache-Control": "private, no-store"}), context=context, run=run, user=request.user)
        from .article_review_billing import reconcile_image_charges
        reconcile_image_charges(user=request.user, run=run, snapshot=result)
        latest = views._latest_review_ready_component_revision(run, context)
        from .article_preview_recovery_state import terminal
        from .article_preview_recovery import applies as recovery_applies
        show_recovery = opted_in and recovery_applies(run,result)
        if show_recovery:
            from .article_preview_recovery import presentation, remember_review
            remember_review(run,result,started)
            request._article_preview_recovery = presentation(run,result,request.user,auto=True,latest=latest is not None)
        if terminal(run) and (not show_recovery or request._article_preview_recovery["state"] != "building"):
            result = {**result,"previewPending":False}
        from .article_review_billing import image_regeneration_cost
        # New-journey founders (P1.10): copy while the preview rebuilds, the
        # copy formats and ``founderDraft``. Legacy orgs get today's payload.
        from .founder_draft_views import founder_draft_review
        export_options, founder_draft = founder_draft_review(context=context, run=run, user=request.user)
        if show_recovery and request._article_preview_recovery.get("draftRevision") == result.get("revision"):
            export_options = {**export_options,"allow_preview_pending": True}
        payload = {**result, "imageRegenerationCostPoints": image_regeneration_cost(context.organization.domain), "componentFeedback": views._component_feedback_from_run(run),
            "articleExport": article_export(result, run_id=run.run_id, latest_run_id=latest.run_id if latest else None, **export_options)}
        if founder_draft is not None:
            payload["founderDraft"] = founder_draft
        response = Response(payload)
        response["Cache-Control"] = "private, no-store"
        return scoped_review_response(response, context=context, run=run, user=request.user, latest_run=latest)

    def post(self, request, run_id):
        context, run, error = self._resolve_run(request, run_id)
        if error is not None:
            return error
        if isinstance(request.data,dict) and request.data.get("action") in {"recoverPreview","confirmPreviewDestination"} and request.query_params.get("preview_recovery") == "1":
            from . import article_preview_recovery as recovery
            confirm = request.data["action"] == "confirmPreviewDestination"
            expected = {"action","expectedRevision","offerId"} if confirm else {"action","expectedRevision"}
            if set(request.data) != expected or (confirm and not isinstance(request.data["offerId"],str)):
                return Response({"reason":"invalid_request"},status=400)
            snapshot = remote_review(run,preview_recovery=True)
            if isinstance(snapshot,Response):
                return snapshot
            if not isinstance(snapshot,dict) or not snapshot.get("revision") or snapshot["revision"] != request.data["expectedRevision"]:
                return Response({"reason":"revision_changed"},status=409)
            if not recovery.applies(run,snapshot) or views._latest_review_ready_component_revision(run,context) is not None:
                return Response({"reason":"revision_changed"},status=409)
            if snapshot.get("previewRecovery",{}).get("state") in ("ready","building","validation_pending") and not recovery.current(run):
                return Response({"reason":"current_preview_available"},status=409)
            try:
                request._article_preview_recovery = recovery.presentation(run,snapshot,request.user,force=True,offer_id=request.data.get("offerId"))
            except recovery.Refused as exc:
                return Response({"reason":exc.reason},status=exc.status)
            return Response({},status=202,headers={"Cache-Control":"private, no-store"})
        from .founder_review_commands import execute
        return execute(request=request, context=context, run=run,
            invoke=lambda: self._post_review(request, context, run),
            readback=lambda: self.get(request, run_id))

    def _post_review(self, request, context, run):
        if run.workflow not in {*views.ARTICLE_WORKFLOWS, "article_system_setup"}:
            return Response({"detail": "This run does not have an article preview."}, status=400)
        setup_revision = (run.workflow == "article_system_setup"
                          and isinstance(request.data, dict)
                          and request.data.get("action") in {"applyUpdate", "applyReview"})
        if views._run_has_external_publish_evidence(run) and not setup_revision:
            return Response({"detail": "This draft has entered publication. Create a revision to edit it."}, status=409)
        data = request.data
        if not isinstance(data, dict):
            return Response({"detail": "Use a JSON review update."}, status=400)
        if data.get("action") in {"applyUpdate", "applyReview"}:
            from .website_review_action_audit import observe_review
            observe_review(request, context, run, data)
            return scoped_review_response(self._apply_update(request, context, run, data),
                context=context, run=run, user=request.user)
        latest = views._latest_review_ready_component_revision(run, context)
        if latest is not None:
            return Response({"detail": "A newer draft is ready. Open it before editing.",
                             "latestRunId": latest.run_id}, status=409)
        payload = dict(request.data)
        if payload.get("action") not in {"editText", "editTextBatch", "regenerateImage", "chooseImage", "refresh", "undo", "discardImage", "allowAI"}:
            return Response({"detail": "Unknown article operation."}, status=400)
        from .website_review_action_audit import observe_review
        observe_review(request, context, run, payload)
        if payload.get("action") == "regenerateImage":
            billing_error = views._reuse_roo_points_authorization_for_article_job(
                run=run, payload={}, domain=context.organization.domain,
                failure_detail="The original article payment could not be verified.",
            )
            if billing_error is not None:
                return billing_error
        receipt = None
        if payload.get("action") == "regenerateImage":
            from .article_review_billing import reserve_image_charge
            receipt, error = reserve_image_charge(user=request.user, context=context, run=run, payload=payload)
            if error is not None:
                return error
        result = remote_review(run, payload=payload)
        if receipt is not None:
            from .article_review_billing import settle_image_charge
            rejected = isinstance(result, Response) and result.status_code in {400, 404, 409, 422}
            pending = isinstance(result, Response) and not rejected
            settle_image_charge(user=request.user, run=run, receipt=receipt, rejected=rejected, pending=pending)
        if isinstance(result,dict) and getattr(request,"query_params",{}).get("preview_recovery")=="1":
            from .article_preview_recovery import applies, presentation
            if applies(run,result):
                request._article_preview_recovery = presentation(run,result,request.user,latest=latest is not None)
        return scoped_review_response(result if isinstance(result, Response) else Response(result),
            context=context, run=run, user=request.user, latest_run=latest)

    def _apply_update(self, request, context, run, data):
        return apply_article_review_update(user=request.user, context=context, run=run, data=data)



def check_approval_comments(run, payload, *, snapshot=None):
    """Require an exact waiver for every current unresolved comment."""
    comments = list(views.VibeMarketingComponentComment.objects.filter(
        run=run, status=views.VibeMarketingComponentCommentStatus.DRAFT).order_by("id"))
    from .article_review_feedback import inherited_feedback
    inherit = run.workflow == "article_revision" or (run.workflow == "article_system_setup"
        and (run.run_request or {}).get("setup_review_candidate_v1"))
    own = list(views.VibeMarketingComponentComment.objects.filter(run=run)) if inherit else []
    inherited = [record for _, record in inherited_feedback(run, own) if record["status"] == "draft"]
    expected = sorted([(str(comment.id), comment.body) for comment in comments] + [(record["id"], record["body"]) for record in inherited])
    waived = payload.get("waivedComments", [])
    if not isinstance(waived, list) or any(not isinstance(item, dict) for item in waived):
        return Response({"detail": "Review unresolved comments before approving."}, status=409)
    actual = sorted((str(item.get("id", "")), item.get("body", "")) for item in waived)
    if actual != expected:
        return Response({"detail": "Comments changed. Apply them or explicitly approve without the current comments.",
                         "code": "unresolved_comments"}, status=409)
    from .article_review_feedback import setup_batch_state
    saved_batch = (run.result or {}).get("component_feedback_latest_batch") or {}
    # An accepted child holds the original review until both the worker and
    # the founder's feedback record reconcile the update.
    if (run.workflow == "article_system_setup" and saved_batch.get("sourceRunId") == run.run_id
            and saved_batch.get("revisionRunId") and saved_batch.get("revisionRunId") != run.run_id):
        return Response({"detail": "Review the latest website update or recover its saved feedback before approving."}, status=409)
    batch = saved_batch if saved_batch.get("revisionRunId") else setup_batch_state(run, saved_batch, snapshot=snapshot) or {}
    if batch.get("status") in {"submitted", "running"} and batch.get("revisionRunId") != run.run_id:
        return Response({"detail": "A revision is in progress. Review that draft before approving."}, status=409)
    return None


def persist_review_metadata(run, changes, *, preserve_other_batch=False):
    """Merge explicit review metadata without replacing current execution facts."""
    from .website_run_authority import event_owned
    if not set(changes) <= {"article_review_approval", "component_feedback_latest_batch"}:
        raise ValueError("Unsupported review metadata.")
    with transaction.atomic():
        fresh = views.ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        result = dict(fresh.result or {})
        for key, value in changes.items():
            current = result.get(key)
            if (key == "component_feedback_latest_batch" and preserve_other_batch
                    and isinstance(current, dict) and current.get("id") != value.get("id")):
                continue
            result[key] = value
        fresh.result = result
        fresh.save(update_fields=["result"] if event_owned(fresh) else ["result", "updated_at"])
        run.result = result
        run.updated_at = fresh.updated_at


def record_review_approval(run, context, payload):
    """Record explicit waivers and accept the completed revision being approved."""
    approval = {
        "revision": payload.get("reviewedRevision"), "waivedComments": payload.get("waivedComments", []),
        "recordedAt": views.timezone.now().isoformat(),
    }
    persist_review_metadata(run, {"article_review_approval": approval})
    result = run.result
    if run.workflow != "article_revision" or not payload.get("acceptDisplayedRevision"):
        return
    source_id = (run.run_request or {}).get("source_run_id") or result.get("source_run_id")
    batch_id = (run.run_request or {}).get("feedback_batch_id") or result.get("feedback_batch_id")
    source = views.ContentFactoryRun.objects.filter(run_id=source_id).first() if source_id else None
    if not batch_id or not source or not views._run_belongs_to_context(source, context):
        return
    from .article_review_feedback import accept_addressed_feedback
    promoted, archived = accept_addressed_feedback(run, source, batch_id)
    for target in (source, run):
        persist_review_metadata(target, {"component_feedback_latest_batch": {
            "id": batch_id, "sourceRunId": source.run_id, "revisionRunId": run.run_id,
            "status": "accepted", "promotedLearningCount": promoted, "archivedLearningCount": archived,
        }})
