"""Explicit reset and recheck. A historical 'clear saved setup' never grants a new scan."""
from dataclasses import replace
from datetime import timedelta
from urllib.parse import quote

from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from founder_tools.services import user_may_use_organization
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from . import website_reset_schedule as schedule
from .models import ArticlePublishStatus, WrittenArticle
from .run_status_contract import TERMINAL
from .website_connections import (
    REPOSITORY_WORKFLOWS, _current_run_scope_filter, archive_repository_templates, bind_verified_website, contract_for,
    observed_source_sha, prepare_website_binding, transition_connection, verify_repository_access,
)
from .website_contract import WebsiteAuthorityError, connection_contract, evidence_digest
from .website_lifecycle import ACTIVE_RESET, REMOVAL_RUNNING, enabled
from .website_models import WebsiteConnection, WebsiteConnectionOperation
from .website_rollout import repository_write_policy

REVIEW_SALT = "article-website-reset-v1"
DURATION = timedelta(minutes=15)
SCANS = ("content_factory_scan", "repo_scan")


def _changed():
    return WebsiteAuthorityError("website_operation_changed", "Your website changed. Review the reset again.")


def retained_placements(organization_id):
    """Read previous deployment identities, never credentials or write authority."""
    receipts = WebsiteConnectionOperation.objects.filter(connection__organization_id=organization_id,
        action="disconnect", payload__has_key="retained_placements").order_by(
            "created_at", "pk").values_list("payload__retained_placements", flat=True)
    return {item["id"]: item for rows in receipts for item in rows}


def placements_before_switch(site):
    """Pin prior placements before a verified rebind changes the selected website."""
    from .website_removal_manifest import PUBLISHED, archive_records
    from .website_contract import SHA_PATTERN
    excluded = set(retained_placements(site.organization_id)) | set(archive_records(site.organization_id))
    rows = WrittenArticle.objects.select_for_update().filter(organization_id=site.organization_id).exclude(
        pk__in=excluded).filter(Q(publish_status__in=(*PUBLISHED, ArticlePublishStatus.PR_OPEN))
            | Q(on_main_verified_at__isnull=False) | Q(live_verified_at__isnull=False)
            | Q(pr_merged_at__isnull=False)).order_by("pk")
    verified = bool(site.repository_id and site.github_repo and SHA_PATTERN.fullmatch(site.verified_sha or "")
                    and site.targets.filter(generation=site.generation, source_sha=site.verified_sha).exists())
    prior = {"connectionId": str(site.pk), "generation": site.generation, "repositoryId": str(site.repository_id),
        "githubRepo": site.github_repo, "branch": site.branch, "appRoot": site.app_root, "siteUrl": site.site_url,
        "sourceVerified": verified, "sourceSha": site.verified_sha}
    by_pr = dict(site.repository_mutations.exclude(pr_url="").exclude(run_id="").values_list("pr_url", "run_id"))
    return [{**prior, "id": str(row.pk), "analyticsId": str(row.analytics_id), "title": row.title,
        "path": row.content_path, "canonicalPath": row.canonical_path, "published": row.publish_status in PUBLISHED,
        "sourceRunId": row.source_run_id, "runId": by_pr.get(row.pr_url, row.source_run_id),
        "run_id": by_pr.get(row.pr_url, row.source_run_id),
        "revision": row.merge_commit_sha or row.on_main_commit_sha} for row in rows]


def blocker(site, user):
    """Explain why another owner decision cannot safely be issued yet."""
    if not user or user.pk != site.authorized_by_id or not user.is_active or not user_may_use_organization(user, site.organization):
        return "owner"
    if site.state != "connected" or not site.repository_id or not site.installation_id:
        return "access"
    if not repository_write_policy(site.organization.domain)["allowed"]:
        return "policy"
    if site.operations.filter(generation=site.generation).filter(
        Q(action="remove-articles", state__in=REMOVAL_RUNNING)
        | Q(action="reset", state__in=ACTIVE_RESET)
        | Q(action__in=("prepare", "cleanup", "setup-pr-merge", "reviewed-article-pr"),
            state__in=("pending", "running", "applying", "awaiting_merge", "awaiting_deployment"))
    ).exists():
        return "busy"
    return None


def _active(site):
    # Match transition_connection's boundary, including pre-generation jobs.
    return ContentFactoryRun.objects.filter(organization_id=site.organization_id, workflow__in=REPOSITORY_WORKFLOWS).filter(
        _current_run_scope_filter(site)
        | (Q(result__run_owner_execution_v1__current_scope__isnull=True)
           & (Q(github_repo__iexact=site.github_repo, run_request__website_connection_id__isnull=True)
              | Q(run_request__website_connection_id=str(site.pk), run_request__connection_generation__isnull=True)))
    ).exclude(status__in=TERMINAL).order_by("pk")


def _effects(config, *, company_id, user, counts, destination=None, lock=False):
    site = config.website_connection
    current = site.targets.filter(generation=site.generation, target_key=config.default_publish_target_id).first()
    target = current.contract if current else {}
    path = target.get("route_path") or target.get("public_path") or ""
    active = list(_active(site).values_list("run_id", "workflow", "status", "run_request__scan_purpose"))
    pending_prs = WrittenArticle.objects.filter(organization_id=site.organization_id,
        publish_status=ArticlePublishStatus.PR_OPEN).exclude(pk__in=retained_placements(site.organization_id)).count()
    # Updated article identity and source paths are included even when the counts don't change.
    articles = list(WrittenArticle.objects.filter(organization_id=site.organization_id).order_by("pk").values_list(
        "id", "analytics_id", "publish_status", "content_path", "canonical_path", "merge_commit_sha", "title",
        "slug", "canonical_url", "pr_number", "source_run_id", "on_main_commit_sha", "live_url", "pr_url"))
    source = dict(contract_for(site), site_url=site.site_url, installation_id=site.installation_id,
        revision=site.configuration_version, source=observed_source_sha(site) or site.verified_sha,
        route=path, target=config.default_publish_target_id)
    held = schedule.snapshot(config, user=user, company_id=company_id, lock=lock)
    impact = {"publishedCount": counts["publishedCount"], "draftCount": counts["draftCount"],
        "activeCount": pending_prs + sum(workflow not in SCANS or purpose == "setup" for _, workflow, _, purpose in active),
        "scheduled": bool(held["auto_publish"] or held["daily_discovery_enabled"] or held["research"])}
    evidence = {"source": source, "destination": destination, "impact": impact,
        "scope": [str(company_id), str(user.pk), str(site.organization_id)],
        "automation": [config.auto_publish, config.daily_discovery_enabled, held],
        "articles": [[str(value) for value in row] for row in articles], "runs": active}
    return impact, evidence_digest(evidence), source, held


def _destination(prepared):
    if prepared is None:
        return None
    meta = prepared.metadata
    return {"githubRepo": meta["github_repo"], "repositoryId": str(meta["repository_id"]),
        "branch": prepared.branch or meta["branch"], "appRoot": prepared.app_root,
        "installationId": str(meta["installation_id"]), "sourceSha": prepared.source_sha}


def review(config, *, company_id, user, counts, prepared=None):
    """Issue short-lived proof of what the user saw. No persistence or authorization."""
    target = _destination(prepared)
    impact, digest, _, _ = _effects(config, user=user, company_id=company_id, counts=counts, destination=target)
    if target:
        impact["destination"] = {k: v for k, v in target.items() if k not in {"installationId", "sourceSha"}}
    return {**impact, "canReset": True, "token": signing.TimestampSigner(salt=REVIEW_SALT).sign(digest)}


def _prepare_move(config, context, user, destination):
    from .vibe_marketing_views import _github_repo_company_conflict_response
    if destination is None:
        return None
    if (not isinstance(destination, dict) or not destination.get("githubRepo")
            or any(not isinstance(destination.get(key, ""), str) for key in ("githubRepo", "branch", "appRoot"))
            or set(destination) - {
            "appRoot", "branch", "githubRepo", "repositoryId"}):
        raise _changed()
    if _github_repo_company_conflict_response(context=context, requested_repo=destination["githubRepo"]) is not None:
        raise WebsiteAuthorityError("website_scope_mismatch", "Choose a website for this startup.")
    prepared = prepare_website_binding(config, user=user, repo=destination["githubRepo"],
        app_root="" if destination.get("appRoot") == "." else destination.get("appRoot"),
        branch=destination.get("branch"), site_url=config.organization.domain)
    resolved = _destination(prepared)
    if destination.get("repositoryId") and str(destination["repositoryId"]) != resolved["repositoryId"]:
        raise _changed()
    site = config.website_connection
    if (str(site.repository_id), site.app_root, site.branch) == (
            resolved["repositoryId"], resolved["appRoot"], resolved["branch"]):
        raise WebsiteAuthorityError("website_configuration_changed", "Choose a different website or reset the current one.")
    # Bind the exact selected branch and directory before retiring the prior binding.
    from .website_source_sync import read_head
    candidate = WebsiteConnection(organization=site.organization, authorized_by=user, github_repo=resolved["githubRepo"],
        branch=resolved["branch"], app_root=prepared.app_root, installation_id=resolved["installationId"],
        repository_id=prepared.metadata["repository_id"])
    sha = read_head(candidate)
    if not sha:
        raise WebsiteAuthorityError("website_operation_changed", "Check the branch and website access before continuing.")
    if prepared.app_root:
        from integrations.services.github_connections import read_bound_repository
        try:
            response = read_bound_repository(candidate, f"https://api.github.com/repos/{candidate.github_repo}"
                f"/contents/{quote(candidate.app_root, safe='/')}?ref={sha}")
            response.raise_for_status()
            directory = response.json()
        except Exception as exc:
            raise _changed() from exc
        if not isinstance(directory, list) or not directory:
            raise WebsiteAuthorityError("website_operation_changed", "Choose the folder that contains your website.")
    return replace(prepared, source_sha=sha)


def _replay(config, user, key, request_digest):
    op = WebsiteConnectionOperation.objects.filter(idempotency_key=key).first()
    if not op:
        return None
    if (op.connection_id != config.website_connection_id or op.action != "reset"
            or op.generation != config.website_connection.generation
            or op.payload.get("requested_by_user_id") != str(user.pk)
            or op.payload.get("request_digest") != request_digest):
        raise _changed()
    return op


def request_reset(config, *, context, user, data, key):
    """Re-authorize, deduplicate and atomically reserve a generation-bound recovery."""
    from .website_removal_manifest import capabilities
    site = config.website_connection
    if not enabled() or data.get("recheck") is not True or not site:
        raise _changed()
    if site.authorized_by_id != user.pk or not user.is_active or not user_may_use_organization(user, site.organization):
        raise WebsiteAuthorityError("website_owner_review_required", "Ask the person who connected this website.", status=403)
    if "restore_schedule" in data:
        return schedule.restore(config, context=context, user=user, data=data)
    owner = {"company_id": str(context.company.pk), "user": user}
    scope = connection_contract(data)
    token = data.get("reset_review")
    review_only = data.get("review_only") is True
    if not scope or (not review_only and (data.get("confirmed") is not True or not isinstance(token, str)
                                         or len(token) > 256 or not token)):
        raise _changed()
    request_digest = evidence_digest({"scope": scope, "revision": data.get("configuration_revision"),
        "token": token, "destination": data.get("destination"), "company": owner["company_id"]})
    identity = "reviewed-reset:" + evidence_digest({"key": key or token, "actor": str(user.pk),
        "organization": str(site.organization_id)})
    if not review_only and (saved := _replay(config, user, identity, request_digest)):
        return saved
    if (scope["website_connection_id"] != str(site.pk) or scope["connection_generation"] != site.generation
            or scope.get("repository_id") not in (None, site.repository_id)
            or str(site.configuration_version) != str(data.get("configuration_revision")) or blocker(site, user)):
        raise _changed()
    prepared = _prepare_move(config, context, user, data.get("destination"))
    if review_only:
        return review(config, counts=capabilities(config), prepared=prepared, **owner)
    # Check GitHub before locks. The installation and selected source must still match inside the lock.
    metadata = verify_repository_access(user=user, repo=site.github_repo, organization=site.organization,
        repository_id=site.repository_id)
    if str(metadata["installation_id"]) != site.installation_id or metadata["github_repo"] != site.github_repo:
        raise _changed()
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=config.organization_id)
        type(config).objects.select_for_update().get(pk=config.pk)
        config.refresh_from_db()
        if saved := _replay(config, user, identity, request_digest):
            return saved
        current = WebsiteConnection.objects.select_for_update().get(pk=site.pk)
        if config.website_connection_id != current.pk or blocker(current, user):
            raise _changed()
        config.website_connection = current
        impact, digest, source, previous = _effects(config, counts=capabilities(config), destination=_destination(prepared),
            lock=True, **owner)
        try:
            reviewed = signing.TimestampSigner(salt=REVIEW_SALT).unsign(token, max_age=DURATION)
        except signing.BadSignature as exc:
            raise _changed() from exc
        if reviewed != digest:
            raise _changed()
        # Never cancel an unpaid draft, merge or publication to make reset look successful.
        if impact["activeCount"]:
            raise WebsiteAuthorityError("website_operation_changed", "Finish the current article work before resetting.")
        archive_repository_templates(config, current)
        previous["route"] = previous["route"] or source["route"]
        previous["moved"] = previous["moved"] or bool(prepared)
        schedule.pause(config, previous)
        if prepared:
            # Retain old connection, placements, source revisions and provenance. Never send a teardown patch.
            new_site = bind_verified_website(config, prepared, user=user, expected=data, check_merge_ability=False)
            previous_op = current.operations.get(generation=current.generation + 1, action="disconnect")
            op = WebsiteConnectionOperation(connection=new_site, generation=new_site.generation, action="reset",
                state="rechecking", payload={"wait_for": str(previous_op.pk)}, receipt={"status": "checking"})
        else:
            op = transition_connection(config, action="reset", expected=data, idempotency_key=identity)
        op.idempotency_key = identity
        op.payload = {**op.payload, "company_id": owner["company_id"], "requested_by_user_id": str(user.pk),
            "request_digest": request_digest, "recheck": True, "source": source, "held_schedule": previous,
            "destination": _destination(prepared), "impact": impact}
        op.receipt = {**op.receipt, "recheck": True, "moved": bool(prepared),
            "schedules_paused": impact["scheduled"]}
        op.next_attempt_at = timezone.now()
        op.save()
        return op


def _check(op):
    """Run the ordinary inventory path with a deterministic request ID and no setup write."""
    from .website_prepare import _prepare_context, _dispatch_prepare_step, start_prepare
    from .website_article_preview import preview_choice
    from .website_discovery import current_inventory
    from .website_setup_owner_approval import requires_owner_click
    context, config, user = _prepare_context(op)
    site = config.website_connection
    if (site.generation != op.generation or site.authorized_by_id != user.pk or site.state != "connected"
            or not user_may_use_organization(user, site.organization)):
        raise _changed()
    if prior := op.payload.get("wait_for"):
        previous = WebsiteConnectionOperation.objects.get(pk=prior, action="disconnect",
            connection__organization_id=site.organization_id)
        if previous.state != "completed":
            if previous.state != "pending":
                raise _changed()
            return "rechecking", {"status": "waiting_for_previous_site"}
    # A crash after start_prepare committed must never recreate or replace a child's consent.
    child = site.operations.filter(action="prepare", generation=site.generation,
        payload__company_id=str(context.company.pk), payload__requested_by_user_id=str(user.pk)).order_by("-created_at").first()
    if child:
        return "completed", {"status": "checking_setup", "prepare_id": str(child.pk)}
    run_id = op.receipt.get("scan_run_id")
    if not run_id:
        outcome = _dispatch_prepare_step(op, context, config, "scan", user=user)
        run_id = outcome.get("run_id") or outcome.get("runId")
        if not run_id:
            raise _changed()
        return "rechecking", {"status": "checking_website", "scan_run_id": run_id}
    run = ContentFactoryRun.objects.filter(run_id=run_id, organization_id=site.organization_id,
        workflow__in=SCANS, run_request__website_connection_id=str(site.pk),
        run_request__connection_generation=site.generation).first()
    if not run or run.status in {"failed", "blocked", "cancelled", "denied"}:
        raise _changed()
    if run.status != "completed":
        return "rechecking", {"status": "checking_website"}
    choice = preview_choice(current_inventory(site))
    if not choice:
        return "rechecking", {"status": "checking_inventory"}
    prior_path = op.payload["source"].get("route")
    # A changed site, new route or unreviewed merge policy requires an explicit fresh decision.
    if (op.payload.get("destination") or not prior_path or choice["mode"] != "existing"
            or choice["candidates"] != [prior_path] or not requires_owner_click(site.organization)):
        return "review_required", {"status": "choose_page", "message": "Choose where your articles should appear."}
    selection = {"version": 1, "mode": "existing", "route": prior_path, "source_sha": choice["sourceSha"]}
    child = start_prepare(config, company_id=context.company.pk, user=user,
        expected={**contract_for(site), "configuration_revision": site.configuration_version,
            "article_preview": selection}, reviewed_reset_id=op.pk)
    return "completed", {"status": "checking_setup", "prepare_id": str(child.pk)}


def advance(identifier):
    """Bounded, lease-fenced follow-up for an explicitly approved reset only."""
    now = timezone.now()
    rows = WebsiteConnectionOperation.objects.filter(pk=identifier, action="reset", state="rechecking",
        payload__recheck=True)
    with transaction.atomic():
        op = rows.select_for_update().filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)).first()
        if not op:
            return
        op.attempts += 1
        op.next_attempt_at = now + timedelta(minutes=3)
        op.save(update_fields=["attempts", "next_attempt_at", "updated_at"])
    later = now + timedelta(seconds=20)
    try:
        if op.created_at < now - timedelta(hours=2):
            raise _changed()
        state, changes = _check(op)
    except Exception as exc:
        count = op.receipt.get("check_failures", 0) + 1
        retryable = not isinstance(exc, WebsiteAuthorityError) or exc.retryable
        if retryable and count < 4:
            state = "rechecking"
            changes = {"status": "check_again", "check_failures": count}
            later = now + timedelta(seconds=30 * 2 ** (count - 1))
        else:
            state = "needs_attention"
            changes = {"status": "check_stopped", "message": "We couldn't finish checking your website. Your articles are still in place."}
    rows.filter(attempts=op.attempts, updated_at=op.updated_at, connection__generation=op.generation,
        connection__state="connected").update(state=state, receipt={**op.receipt, **changes},
            next_attempt_at=later if state == "rechecking" else None, updated_at=timezone.now())
