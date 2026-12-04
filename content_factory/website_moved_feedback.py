"""Recover one proved unapplied directory pin onto a separate, current founder review."""

from types import SimpleNamespace
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5
import re

from rest_framework.response import Response
from integrations import http_client
from workflow_runs.models import ContentFactoryRun

from . import website_setup_preview as visual, website_unapplied_feedback as feedback
from .activation import mapping
from .models import VibeMarketingComponentComment as Comment
from .run_review_source import verify_review_ref
from .website_abandoned_update import _changed, require_feedback_reviewer, _unavailable
from .website_connections import authority_guard, contract_for, observed_source_sha, verify_repository_head
from .website_feedback_listing import listing_paths, unchanged_listing
from .website_hosted_build import current_setup_scan_source
from .website_operations import deletion_epoch
from .service_capabilities import require_writable

KIND = "source_changed"
RECORD = "source_changed_feedback_v1"
PIN = re.compile(r"element-[0-9a-f]{28}")
REMOVE = re.compile(
    r"(?:please\s+)?(?:remove|delete)\s+(?:(?:this|the|selected)\s+)?"
    r"(?:component|label|eyebrow|overline|kicker|element)(?:\s+please)?[.!]?",
    re.I,
)


def _key(batch, head, step):
    return f"rebase-{batch}-{head}-{step}"


def _started(site, batch, head, step):
    key = _key(batch, head, step)
    workflow = "repo_scan" if step == "scan" else "article_system_setup"
    return ContentFactoryRun.objects.filter(
        organization=site.organization,
        github_repo=site.github_repo,
        workflow=workflow,
        run_request__client_request_id=key,
        run_request__website_connection_id=str(site.pk),
        run_request__connection_generation=site.generation,
    ).first()


def _reservation(site, batch, head, step):
    key = _key(batch, head, step)
    operation = site.operations.filter(
        action="workflow", generation=site.generation, idempotency_key=f"{site.pk}:workflow:{key}"
    ).first()
    if operation:
        return "waiting" if operation.state in {"pending", "running"} else "blocked"
    return None


def _scan(site, head, batch):
    scan = _started(site, batch, head, "scan")
    if scan and scan.status != "completed":
        return None, "blocked" if scan.status in {
            "failed",
            "cancelled",
            "error",
            "blocked",
            "denied",
        } else "waiting"
    runs = ContentFactoryRun.objects.filter(
        organization=site.organization,
        github_repo=site.github_repo,
        workflow="repo_scan",
        status="completed",
        result__result__repo_head_sha=head,
        run_request__website_connection_id=str(site.pk),
        run_request__connection_generation=site.generation,
    )
    for item in runs.order_by("-created_at")[:12]:
        if current_setup_scan_source(site, scan_run_id=item.run_id) == head:
            return item.run_id, "prepare"
    return None, "blocked" if scan else (_reservation(site, batch, head, "scan") or "scan")


def _phase(run, site, public, head):
    saved = mapping(mapping(run.result).get(RECORD)).get(public["batchId"]) or {}
    preview = _started(site, public["batchId"], head, "prepare")
    if preview:
        if saved.get("runId") == preview.run_id and saved.get("head") == head:
            return {"phase": "ready", "successorId": preview.run_id}
        if visual.recoverable(preview):
            captured, bound = visual.visual_for(preview, site.organization)
            if (
                bound
                and bound.pk == site.pk
                and captured.get("kind") == "exact"
                and visual.has_editor_assets(captured)
                and captured.get("source_sha") == head
            ):
                if Comment.objects.filter(run=preview).exists() or feedback.latest(preview):
                    return {"phase": "blocked"}
                return {"phase": "carry", "successorId": preview.run_id, "newRevision": captured["revision"]}
        return {
            "phase": "blocked"
            if preview.status in {"failed", "cancelled", "completed", "error", "blocked", "denied"}
            else "waiting"
        }
    stage = _reservation(site, public["batchId"], head, "prepare")
    if stage:
        return {"phase": stage}
    scan_id, phase = _scan(site, head, public["batchId"])
    return {"phase": phase, **({"scanId": scan_id} if scan_id else {})}


def _pin(run, site, identity):
    proof = feedback._proof(identity)
    rows, _ = feedback._restorable_comments(run, proof)
    if len(rows) != 1:
        raise _changed()
    note = rows[0]
    route = mapping(note.context).get("pageUrl")
    if (
        note.component_type != "text"
        or not PIN.fullmatch(note.component_id)
        or not REMOVE.fullmatch(note.body.strip())
        or not isinstance(route, str)
    ):
        raise _changed()
    original, bound = visual.visual_for(run, site.organization)
    if (
        not bound
        or bound.pk != site.pk
        or mapping(original.get("directory")).get("route", "").rstrip("/") != route.rstrip("/")
    ):
        raise _changed()
    listing_paths(site.app_root, route)
    return note, route, proof


def _worker(run, fresh, payload):
    from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config

    config = _content_factory_remote_config()
    if not config["enabled"]:
        raise _unavailable()
    url = (
        f"{config['base_url']}/api/runs/{quote(run.run_id, safe='')}/article-review/"
        f"reanchor-label/{quote(fresh.run_id, safe='')}"
    )
    try:
        reply = http_client.request(
            "POST",
            url,
            headers=_content_factory_headers(),
            json=payload,
            timeout=(3, 30),
            allow_redirects=False,
        )
        if reply.status_code == 409:
            raise _changed()
        if reply.status_code != 200:
            raise _unavailable()
        try:
            receipt = reply.json()
        except ValueError as exc:
            raise _unavailable() from exc
    except http_client.RequestException as exc:
        raise _unavailable() from exc
    if (
        not isinstance(receipt, dict)
        or receipt.get("runId") != fresh.run_id
        or receipt.get("blob") != payload["blob"]
        or receipt.get("previewRevision") != payload["newRevision"]
        or not PIN.fullmatch(str(receipt.get("componentId")))
    ):
        raise _changed()
    return receipt["componentId"]


def _carry(run, site, user, offer, source, identity, note, route, proof):
    head, batch = offer["targetSha"], offer["batchId"]
    fresh = _started(site, batch, head, "prepare")
    if fresh is None or fresh.run_id != offer["successorId"]:
        raise _changed()
    captured, _ = visual.visual_for(fresh, site.organization)
    branch = mapping(fresh.result).get("branch_name") or mapping(
        mapping(fresh.result).get("article_system_setup")
    ).get("branch_name")
    if (
        not branch
        or branch == site.branch
        or captured.get("revision") != offer["newRevision"]
        or mapping(captured.get("directory")).get("route", "").rstrip("/") != route.rstrip("/")
    ):
        raise _changed()
    verify_review_ref(site, branch, captured["candidate_sha"])
    blob, template = unchanged_listing(site, route, source["candidate_sha"], head, captured["candidate_sha"])
    component = _worker(
        run,
        fresh,
        {
            "oldCandidate": source["candidate_sha"],
            "newCandidate": captured["candidate_sha"],
            "batchId": batch,
            "originalRevision": offer["previewRevision"],
            "newRevision": offer["newRevision"],
            "sourceSha": head,
            "source": template,
            "blob": blob,
            "route": route,
            "commentId": str(note.pk),
            "body": note.body,
            "componentId": note.component_id,
        },
    )
    verify_repository_head(site, head)
    verify_review_ref(site, branch, captured["candidate_sha"])
    with authority_guard(
        {**contract_for(site), "configuration_revision": offer["configurationRevision"]}, action="read"
    ) as current:
        require_feedback_reviewer(user, current)
        parent = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        target = ContentFactoryRun.objects.select_for_update().get(pk=fresh.pk)
        if observed_source_sha(current) != head:
            raise _changed()
        phase = _phase(parent, current, offer, head)
        if phase == {"phase": "ready", "successorId": fresh.run_id}:
            return
        if (
            phase.get("phase") != "carry"
            or phase.get("newRevision") != offer["newRevision"]
            or feedback._candidate(parent, current, lock=True, historical=True)[1] != identity
        ):
            raise _changed()
        rows, _ = feedback._restorable_comments(parent, proof, lock=True)
        if len(rows) != 1 or any(
            getattr(rows[0], k) != getattr(note, k)
            for k in (
                "pk",
                "component_id",
                "body",
                "actor_id",
                "context",
                "anchor",
                "component_type",
                "component_label",
            )
        ):
            raise _changed()
        comment = Comment.objects.create(
            id=uuid5(NAMESPACE_URL, f"mlai:directory-recovery:{fresh.run_id}:{note.pk}"),
            run=target,
            actor_id=note.actor_id,
            component_id=component,
            component_type=note.component_type,
            component_label=note.component_label,
            body=note.body,
            selector=f'[data-cf-component-id="{component}"]',
            anchor={"x": 0.5, "y": 0.5, "createdFrom": "component"},
            context={
                "pageUrl": route,
                "previewMode": "setup",
                "textExcerpt": note.component_label,
                "sourceCommentId": str(note.pk),
                "sourceRunId": run.run_id,
            },
        )
        result = dict(parent.result)
        result[RECORD] = {
            **mapping(result.get(RECORD)),
            batch: {
                "runId": target.run_id,
                "head": head,
                "commentId": str(comment.id),
                "sourceCommentId": str(note.id),
                "revision": offer["newRevision"],
                "founderId": str(user.pk),
                "blob": blob,
            },
        }
        ContentFactoryRun.objects.filter(pk=parent.pk).update(result=result)


def handle(run, site, context, request, *, submit):
    from .vibe_marketing_views import VibeMarketingArticleSystemSetupView, VibeMarketingScanView

    public, identity, source, _ = feedback._candidate(run, site, historical=True)
    head = observed_source_sha(site)
    if not head or head == source["default_sha"]:
        raise _changed()
    note, route, proof = _pin(run, site, identity)
    base = {**public, "kind": KIND, "targetSha": head, "configurationRevision": site.configuration_version}
    offer = {**base, **_phase(run, site, base, head)}
    if not submit:
        return Response({"recovery": offer})
    submitted = {k: v for k, v in request.data.items() if k not in {"company_id", "companyId"}}
    if submitted != offer:
        if offer["phase"] == "ready" and submitted.get("phase") == "carry":
            record = mapping(mapping(run.result).get(RECORD)).get(offer["batchId"]) or {}
            previous = {
                **base,
                "phase": "carry",
                "successorId": offer["successorId"],
                "newRevision": record.get("revision"),
            }
            if record.get("founderId") == str(request.user.pk) and submitted == previous:
                return Response({"status": "advanced"})
        raise _changed()
    require_writable()
    verify_repository_head(site, head)
    phase = offer["phase"]
    if phase == "carry":
        _carry(run, site, request.user, offer, source, identity, note, route, proof)
    elif phase in ("scan", "prepare"):
        key = _key(public["batchId"], head, phase)
        data = {
            **contract_for(site),
            "company_id": str(context.company.pk),
            "configuration_revision": site.configuration_version,
            "deletion_epoch": deletion_epoch(site),
            "idempotency_key": key,
            "expected_source_sha": head,
        }
        if phase == "scan":
            data.update(scan_purpose="inventory", force_refresh=True)
            handler = VibeMarketingScanView()
        else:
            data.update(
                source_scan_run_id=offer["scanId"],
                repair_setup=True,
                article_surface_mode="existing",
                article_surface_url=route,
            )
            handler = VibeMarketingArticleSystemSetupView()
        with authority_guard(data, action="read") as current:
            require_feedback_reviewer(request.user, current)
            if (
                current.configuration_version != offer["configurationRevision"]
                or observed_source_sha(current) != head
            ):
                raise _changed()
        reply = handler.post(
            SimpleNamespace(
                user=request.user,
                method="POST",
                data=data,
                META={},
                query_params={"company_id": data["company_id"]},
                headers={"Idempotency-Key": key},
            )
        )
        if not 200 <= reply.status_code < 300:
            return reply
    else:
        raise _changed()
    return Response({"status": "advanced"})
