"""Founder-approved article withdrawal and website removal via the durable operation outbox."""
from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun
from . import website_removal_provider as provider
from .models import OrganizationContentConfig, WrittenArticle
from .website_connections import contract_for
from .website_contract import WebsiteAuthorityError, connection_contract
from .website_models import WebsiteConnection, WebsiteConnectionOperation
from .website_removal_manifest import (
    ACTION, IN_FLIGHT, archive_records, binding, can_manage, digest, invalid, inventory, validate_plan,
)
from .website_rollout import require_repository_write_policy

ACTIVE = ("planning", *IN_FLIGHT)
REVIEW_TTL = timedelta(minutes=20)


def _allowed(scope):
    if (not settings.ARTICLES_WEBSITE_REMOVAL_ENABLED
            or (scope == "all" and not settings.ARTICLES_WEBSITE_BULK_REMOVAL_ENABLED)):
        raise WebsiteAuthorityError("website_writes_paused", "This removal isn’t available yet.", status=403)


def _owner(site, user):
    if not can_manage(site, user):
        raise WebsiteAuthorityError("website_owner_review_required",
                                    "Ask the person who connected this website to review removal.", status=403)


def _locks(org_id):
    Organization.objects.select_for_update().get(pk=org_id)
    config = OrganizationContentConfig.objects.select_for_update().get(organization_id=org_id)
    if not config.website_connection_id:
        raise invalid("Select the website first.")
    site = WebsiteConnection.objects.select_for_update().get(pk=config.website_connection_id, organization_id=org_id)
    return site, config


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise invalid("Choose an article or an existing removal request.") from exc


def _lookup(site, company_id, operation_id=None):
    qs = site.operations.filter(action=ACTION, payload__company_id=str(company_id))
    if operation_id:
        op = qs.filter(pk=_uuid(operation_id)).first()
        if not op:
            raise WebsiteAuthorityError("website_connection_not_found", "This removal was not found.", status=404)
        return op
    return qs.order_by("-created_at", "-pk").first()


def _target(data, site):
    contract = connection_contract(data)
    if (not contract or contract.get("website_connection_id") != str(site.pk)
            or contract.get("connection_generation") != site.generation
            or str(data.get("configuration_revision")) != str(site.configuration_version)
            or contract.get("repository_id", site.repository_id) != site.repository_id
            or not site.repository_id or not site.installation_id or not site.branch):
        raise invalid()


def _selection(data):
    scope = data.get("scope")
    if scope not in ("all", "article", "withdraw") or scope == "all" and data.get("article_id"):
        raise invalid("Choose one article or review the whole website.")
    return scope, _uuid(data.get("article_id")) if scope != "all" else None


def _idle(site, exclude=None):
    others = site.operations.filter(generation=site.generation).exclude(pk=exclude)
    if (others.filter(action=ACTION, state__in=IN_FLIGHT).exists()
            or others.filter(action__in=["cleanup", "disconnect", "reset", "purge", "prepare", "reviewed-article-pr"],
                             state__in=["pending", "running", "rechecking", *IN_FLIGHT]).exists()
            or ContentFactoryRun.objects.filter(organization_id=site.organization_id, github_repo=site.github_repo,
                                                status__in=["queued", "running"]).exists()):
        raise invalid("Another website change is in progress. Wait for it to finish before removing articles.")


def _receipt(op, state, message, **extra):
    op.state = state
    op.receipt = {"status": state, "message": message, "scope": op.payload.get("scope", ""),
                  "article_id": op.payload.get("article_id"), **extra}
    op.next_attempt_at = timezone.now() if state in ACTIVE else None


def _save(op):
    op.save(update_fields=["payload", "state", "receipt", "attempts", "updated_at", "next_attempt_at"])


def stop_for_revocation(connection):
    """Under the website lock, retire old authority while keeping ambiguous results honest."""
    old = connection.operations.select_for_update().filter(
        action=ACTION, generation__lt=connection.generation,
        state__in=[*ACTIVE, "review_required", "needs_access", "blocked"])
    for op in old:
        if not isinstance(op.payload, dict):
            op.payload = {}
        if op.payload.get("submitted") or op.state in IN_FLIGHT:
            _receipt(op, "blocked", "Access stopped. A change may already be open. Check your website before continuing.",
                     needs_help=True)
        else:
            _receipt(op, "cancelled", "Access stopped. No removal was submitted.")
        if isinstance(op.payload.get("plan"), dict):
            op.payload["plan"].pop("preview", None)
        _save(op)


@transaction.atomic
def plan(config, user, company_id, data):
    scope, article_id = _selection(data)
    _allowed(scope)
    site, config = _locks(config.organization_id)
    _target(data, site)
    _owner(site, user)
    same = site.operations.filter(action=ACTION, generation=site.generation,
        payload__company_id=str(company_id), payload__scope=scope,
        payload__requested_by_user_id=str(user.pk), state__in=ACTIVE)
    for existing in same:
        if existing.payload["article_id"] == article_id:
            return existing
    _idle(site)
    # Older read-only plans are superseded. Never supersede accepted work.
    for previous in site.operations.filter(action=ACTION, state__in=["review_required", "needs_access", "planning"]):
        _receipt(previous, "cancelled", "A newer review is available.")
        previous.payload.get("plan", {}).pop("preview", None)
        _save(previous)
    op = WebsiteConnectionOperation(connection=site, generation=site.generation, action=ACTION,
         idempotency_key=f"article-removal:{site.pk}:{uuid4()}", payload={
             "scope": scope, "article_id": article_id, "company_id": str(company_id),
             "requested_by_user_id": str(user.pk), "attempt": 1, "binding": binding(site),
             "removal_access": data.get("removal_access") is True})
    if site.state != "connected" and not op.payload["removal_access"]:
        _receipt(op, "needs_access", "Reconnect to review removal. Publishing will stay off.")
    else:
        try:
            contents = inventory(site, config, scope, article_id)
            op.payload.update(inventory=contents, setup_run_ids=[contents.get("setup_run_id")])
            _receipt(op, "planning", "Checking what will change. Nothing has been removed.")
        except WebsiteAuthorityError as exc:
            _receipt(op, "blocked", str(exc))
    op.save(force_insert=True)
    return op


def _review_digest(op):
    return digest({key: op.payload[key] for key in (
        "binding", "scope", "article_id", "company_id", "requested_by_user_id", "inventory", "plan",
        "expires", "removal_access")} | {"operation": str(op.pk)})


def _fresh(op, site, config, *, compare_inventory=True):
    p = op.payload
    if (binding(site) != p["binding"] or op.generation != site.generation
            or str(site.authorized_by_id) != p["requested_by_user_id"]
            or config.website_connection_id != site.pk
            or (site.state != "connected" and not p["removal_access"])):
        raise invalid()
    if compare_inventory and inventory(site, config, p["scope"], p["article_id"]) != p["inventory"]:
        raise invalid()


@transaction.atomic
def apply(config, user, company_id, data):
    """Lock the exact review once. A repeated acceptance returns its existing receipt."""
    scope, article_id = _selection(data)
    site, config = _locks(config.organization_id)
    _owner(site, user)
    if not data.get("operation_id"):
        raise invalid()
    op = _lookup(site, company_id, data["operation_id"])
    p = op.payload
    if (data.get("confirmed") is not True or str(user.pk) != p["requested_by_user_id"]
            or (scope, article_id) != (p["scope"], p["article_id"])
            or not p.get("review_digest") or data.get("proposal_digest") != p["review_digest"]):
        raise invalid()
    if p.get("accepted_at"):
        return op
    _allowed(scope)
    require_repository_write_policy("cleanup", site.organization.domain)
    _target(data, site)
    _idle(site, exclude=op.pk)
    _fresh(op, site, config)
    if op.state != "review_required" or p["expires"] <= timezone.now().timestamp() or _review_digest(op) != p["review_digest"]:
        raise invalid()
    approved = p["plan"]
    if scope != "withdraw":
        p["approved_restoration"] = {"plan_digest": approved["plan_digest"],
            "expected_base_sha": approved["source_sha"], "approved_by_user_id": str(user.pk),
            "workflow_paths": approved["workflow_paths"]}
    p["accepted_at"] = timezone.now().isoformat()
    op.attempts = 0
    _receipt(op, "applying", "Requesting the reviewed change. It isn’t live yet.")
    _save(op)
    return op


def validate_worker_scope(op, payload):
    """Fence every worker read and write to the exact selected items and reviewed site."""
    p, action = op.payload, payload.get("action")
    if payload.get("app_root") == "":
        payload = {**payload, "app_root": "."}
    if (op.state not in ("planning", "applying") or p["scope"] == "withdraw"
            or action not in {"restoration_read", "restoration"}
            or any(payload.get(k) != v for k, v in provider.worker_scope(p).items())
            or str(payload.get("repository_id")) != str(op.connection.repository_id)
            or str(payload.get("connection_generation")) != str(op.generation)
            or str(payload.get("website_connection_id")) != str(op.connection_id)
            or payload.get("run_id") not in (None, "", str(op.pk))
            or p["binding"] != binding(op.connection)
            or str(op.connection.authorized_by_id) != p["requested_by_user_id"]):
        raise invalid()
    _owner(op.connection, op.connection.authorized_by)
    if action == "restoration":
        _allowed(p["scope"])
        require_repository_write_policy("cleanup", op.connection.organization.domain)
        if (op.state != "applying" or not p.get("submitted") or p.get("reconciling")
                or not p.get("accepted_at") or not p.get("review_digest")
                or _review_digest(op) != p["review_digest"]
                or payload.get("plan_digest") != p["plan"]["plan_digest"]
                or payload.get("expected_base_sha") != p["plan"]["source_sha"]):
            raise invalid()


@transaction.atomic
def revalidate_claim(op):
    site, config = _locks(op.connection.organization_id)
    fresh = site.operations.select_for_update().get(pk=op.pk)
    if fresh.state != op.state or fresh.attempts != op.attempts or fresh.state != "applying":
        raise invalid()
    _owner(site, site.authorized_by)
    _fresh(fresh, site, config)
    _idle(site, exclude=fresh.pk)
    _allowed(fresh.payload["scope"])
    require_repository_write_policy("cleanup", site.organization.domain)
    if _review_digest(fresh) != fresh.payload["review_digest"]:
        raise invalid()


def _finish(op, site, config):
    """Mark a publication archived only after all live checks. Never destroy a saved draft."""
    scope = op.payload["scope"]
    if scope == "withdraw":
        selected = op.payload["inventory"]["selected"][0]
        changed = WrittenArticle.objects.filter(pk=selected["id"], organization=site.organization,
            publish_status="pr_open", pr_url=selected["url"]).update(publish_status="pr_closed")
        if changed != 1:
            raise invalid()
        _receipt(op, "completed", "The proposed change is closed. Your draft is saved.")
        return
    _receipt(op, "completed", "Removal verified. Your private copies are saved.", remaining=0)
    if scope == "all" and site.state != "disconnected":
        # A new generation fences all older work. No unrelated branches or grants are touched.
        _save(op)
        from .website_disconnect import start_disconnect
        transition = start_disconnect(config, user=site.authorized_by,
            data={**contract_for(site), "remove_setup": False})
        transition.receipt["removal_id"] = str(op.pk)
        transition.save(update_fields=["receipt"])
        op.payload["disconnect_id"] = str(transition.pk)
        op.receipt["message"] = "Articles removed. Disconnecting publishing is still pending."


@transaction.atomic
def _claim(identifier):
    original = WebsiteConnectionOperation.objects.select_related("connection").get(pk=identifier, action=ACTION)
    site, config = _locks(original.connection.organization_id)
    op = site.operations.select_for_update().filter(pk=identifier).first()
    now = timezone.now()
    if not op or op.state not in ACTIVE or not op.next_attempt_at or op.next_attempt_at > now:
        return None
    # An expired worker lease may represent an uncertain write. Bound crashes
    # even when the worker never reached _settle or the transaction rolled back.
    lost = op.payload.get("leases_without_result", 0)
    if lost >= 3:
        if op.payload.get("submitted"):
            _hold(op)
        else:
            _receipt(op, "blocked", "We couldn’t finish this check. Review removal again.")
        _save(op)
        return None
    op.payload["leases_without_result"] = lost + 1
    op.attempts += 1
    op.next_attempt_at = now + timedelta(minutes=6)
    _save(op)
    return op


def _work(op):
    p = op.payload
    user = op.connection.authorized_by
    if not user or binding(op.connection) != p["binding"] or str(user.pk) != p["requested_by_user_id"]:
        raise invalid()
    _owner(op.connection, user)
    provider.verify_actor(op.connection, user)
    if op.state == "planning":
        if p["scope"] == "withdraw":
            return "review", provider.withdrawal_plan(op), None
        original, complete = provider.preflight(op)
        if not complete:
            return "preflight", original, None
        raw = provider.worker_request(op)
        if raw.get("base_sha") != original["sha"]:
            raise invalid()
        review = validate_plan(raw, p["inventory"], p["scope"])
        provider.check_workflow_grant(op.connection, review)
        review["original"] = original
        return "review", review, None
    if op.state == "applying":
        reconcile_only = bool(p.get("submitted"))
        if not reconcile_only:
            provider.check_workflow_grant(op.connection, p["plan"])
            revalidate_claim(op)
        p.update(submitted=True, reconciling=reconcile_only)
        # Persist the uncertainty boundary before the first possible provider write.
        if not WebsiteConnectionOperation.objects.filter(
                pk=op.pk, state="applying", attempts=op.attempts,
                connection__generation=op.generation).update(payload=p):
            raise invalid()
        if p["scope"] == "withdraw":
            provider.withdraw(op, reconcile_only=reconcile_only)
            return "completed", {}, 0
        result = provider.worker_request(op, apply=True, reconcile_only=reconcile_only)
        return "proposed", provider.validate_applied(op, result), None
    return provider.observe(op)


def _hold(op):
    """Stop automation without unlocking an uncertain write or advertising delivery."""
    from .website_live_status import raise_staff_alert
    op.next_attempt_at = None
    op.receipt.update(message="We couldn’t confirm the result. Check the website with the MLAI team.",
                      needs_help=True)
    if not op.payload.get("alert_reserved"):
        op.payload["alert_reserved"] = True
        transaction.on_commit(lambda: raise_staff_alert(op.connection, code="deployment_verification_required",
                                                         source_sha=f"removal-{op.pk}"), robust=True)


@transaction.atomic
def _settle(claim, outcome):
    site, config = _locks(claim.connection.organization_id)
    op = site.operations.select_for_update().filter(pk=claim.pk, attempts=claim.attempts, state=claim.state).first()
    if not op:
        return
    p = op.payload
    p.pop("leases_without_result", None)
    kind, data, remaining = outcome
    now = timezone.now()
    try:
        _fresh(op, site, config, compare_inventory=kind in ("review", "completed"))
        if not site.authorized_by:
            raise invalid()
        _owner(site, site.authorized_by)
    except WebsiteAuthorityError:
        kind, data = "blocked", "Your website changed. Review it again."
    if kind in ("blocked", "access", "retry"):
        if p.get("submitted"):
            if op.attempts >= 8 or kind in ("blocked", "access"):
                _hold(op)
            else:
                op.receipt["message"] = "Checking what changed. We won’t submit the same change twice."
                op.next_attempt_at = now + timedelta(seconds=min(300, 10 * 2**op.attempts))
        elif kind == "retry" and op.attempts < 3:
            op.next_attempt_at = now + timedelta(seconds=30)
        else:
            _receipt(op, "needs_access" if kind == "access" else "blocked", data)
    elif kind == "preflight":
        p["original"] = data
        op.attempts = 0
        _receipt(op, "planning", "Checking the original pages. Nothing has been removed.")
    elif kind == "review":
        p.update(plan=data, expires=(now + REVIEW_TTL).timestamp())
        p["review_digest"] = _review_digest(op)
        _receipt(op, "review_required", "Review what changes before you confirm.")
    elif kind == "proposed":
        p["provider"] = data
        op.attempts = 0
        _receipt(op, "awaiting_merge", "Your website needs approval before the change can go live.")
    elif kind == "closed":
        _receipt(op, "cancelled", "The proposed change was closed without merging.")
    elif kind == "completed":
        p["observed"] = data
        _finish(op, site, config)
    elif kind in ("open", "deploying"):
        if kind == "deploying":
            p["observed"] = data
            _receipt(op, "awaiting_deployment", "Waiting for your website to update.", remaining=remaining)
        if now > op.created_at + timedelta(days=3):
            _hold(op)
        else:
            op.next_attempt_at = now + timedelta(seconds=60 if kind == "deploying" else 180)
    if op.state not in ACTIVE and op.state != "review_required":
        p.get("plan", {}).pop("preview", None)
    _save(op)


def recheck(operation_id):
    """Advance at most one leased stage. Reconciliation never replays an uncertain write."""
    op = _claim(operation_id)
    if op is None:
        return False
    try:
        outcome = _work(op)
    except WebsiteAuthorityError as exc:
        if exc.authority_code in {"github_authorization_required", "github_repository_unavailable"}:
            outcome = ("access", "Reconnect to review removal. Publishing will stay off.", None)
        elif exc.retryable:
            outcome = ("retry", "We couldn’t verify the website. Check access and try again.", None)
        else:
            outcome = ("blocked", str(exc), None)
    except Exception:
        # Do not expose provider response bodies, credentials or private source.
        outcome = ("retry", "We couldn’t verify the website. Try again or get help.", None)
    _settle(op, outcome)
    return True


def _can_cancel(op):
    return (not op.payload.get("submitted")
            and (op.state in ("blocked", "needs_access") or
                 (op.state in ("planning", "review_required") and not op.payload.get("accepted_at"))))


def public_record(op, *, user=None):
    if not op:
        return None
    p, receipt = op.payload, op.receipt
    contents, plan_data = p.get("inventory", {}), p.get("plan", {})
    blocked = op.state in ("blocked", "needs_access") or receipt.get("needs_help")
    message = receipt.get("message", "")
    disconnect_pending = False
    if p.get("disconnect_id"):
        state = op.connection.operations.filter(pk=p["disconnect_id"], action="disconnect").values_list(
            "state", flat=True).first()
        disconnect_pending = state != "completed"
        if not disconnect_pending:
            message = "Removal verified. Article publishing is disconnected."
        elif state != "pending":
            message = "Articles removed. Check website access to finish disconnecting."
    can_cancel = can_apply = False
    if user and str(user.pk) == p["requested_by_user_id"] and _can_cancel(op):
        try:
            _owner(op.connection, user)
            can_cancel = True
            _allowed(p["scope"])
            require_repository_write_policy("cleanup", op.connection.organization.domain)
            can_apply = (op.state == "review_required" and p["expires"] > timezone.now().timestamp()
                         and p["binding"] == binding(op.connection))
        except WebsiteAuthorityError:
            pass
    return {"canApply": can_apply, "canCancel": can_cancel, "id": str(op.pk), "state": op.state, "scope": p["scope"], "articleId": p["article_id"],
            "domain": p["binding"]["domain"], "disconnectPending": disconnect_pending,
            "articles": [{key: item[key] for key in ("id", "title", "url")}
                         for item in contents.get("selected", [])],
            "draftCount": contents.get("draft_count", 0), "removePage": plan_data.get("remove_page", False),
            "blockers": [message] if blocked else [], "message": message,
            "proposalDigest": p.get("review_digest") if op.state == "review_required" else None,
            "preview": plan_data.get("preview") if op.state == "review_required" else None,
            "reviewUrl": p.get("provider", {}).get("pr_url") if op.state == "awaiting_merge" else None,
            "remaining": receipt.get("remaining"), "needsHelp": bool(receipt.get("needs_help"))}


@transaction.atomic
def change_request(config, user, company_id, data):
    site, _ = _locks(config.organization_id)
    _owner(site, user)
    if not data.get("operation_id"):
        raise invalid()
    op = _lookup(site, company_id, data["operation_id"])
    if str(user.pk) != op.payload["requested_by_user_id"]:
        raise invalid()
    if data["phase"] == "cancel":
        if not _can_cancel(op):
            raise invalid("This change was already submitted. Check the result first.")
        _receipt(op, "cancelled", "Removal cancelled. Nothing has changed.")
        op.payload.get("plan", {}).pop("preview", None)
        _save(op)
    elif op.state in ACTIVE and op.next_attempt_at is None and op.receipt.get("needs_help"):
        # A manual check can only ever wake a read-only reconciliation.
        op.next_attempt_at = timezone.now()
        op.payload.pop("leases_without_result", None)
        op.receipt.pop("needs_help", None)
        _save(op)
    return op


class WebsiteArticleRemovalView(APIView):
    """Read the company's removal receipt or request an explicitly scoped action."""

    def get(self, request):
        from .website_views import _context
        context, config, error = _context(request)
        if error:
            return error
        if request.query_params.get("archive") == "1":
            archive = archive_records(config.organization_id)
            return Response({"archivedArticles": [
                {key: row[key] for key in ("id", "title", "url", "sourceRunId")} for row in archive.values()]})
        if not config.website_connection_id:
            return Response({"removal": None})
        try:
            op = _lookup(config.website_connection, context.company.pk, request.query_params.get("operation_id"))
            return Response({"removal": public_record(op, user=request.user)})
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)

    def post(self, request):
        from .website_views import _context
        context, config, error = _context(request)
        if error:
            return error
        try:
            phase = request.data.get("phase")
            if phase == "plan":
                op = plan(config, request.user, context.company.pk, request.data)
            elif phase == "apply":
                op = apply(config, request.user, context.company.pk, request.data)
            elif phase in ("check", "cancel"):
                op = change_request(config, request.user, context.company.pk, request.data)
            else:
                raise invalid()
            return Response({"removal": public_record(op, user=request.user)})
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)
