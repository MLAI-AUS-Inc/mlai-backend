"""Identify the exact, owned publication that advanced a registered recipe."""

import logging

from integrations.services.github_connections import read_bound_repository
from workflow_runs.models import ContentFactoryRun

from . import website_model_led_setup as model_led
from .activation import mapping
from .models import OrganizationContentConfig
from .website_contract import SHA_PATTERN
from .website_models import WebsiteRepositoryMutation


logger = logging.getLogger(__name__)
MERGE = "model_led_publication_merge"


def _owned_receipt(site, run, source):
    from .website_connections import contract_for, scoped_run_contract
    from .website_operations import deletion_epoch

    result = mapping(run.result)
    intent = mapping(result.get("publish_merge_intent"))
    saved = scoped_run_contract(run)
    scope = contract_for(site)
    number, head = intent.get("pr_number"), intent.get("head_sha")
    previous = site.verified_sha
    if (run.status != "completed" or result.get("merge_status") != "merged"
            or (result.get("merge_sha") or mapping(result.get("merge_response")).get("sha")) != source
            or type(number) is not int or number < 1 or not SHA_PATTERN.fullmatch(str(head or ""))
            or not intent.get("head_branch") or intent.get("base_branch") != site.branch
            or intent.get("source_sha") != previous or saved.get("expected_source_sha") != previous
            or intent.get("run_id") != run.run_id or saved.get("deletion_epoch", 0) != deletion_epoch(site)
            or any(saved.get(key) != value or intent.get(key) != value for key, value in scope.items())):
        return None
    if not WebsiteRepositoryMutation.objects.filter(connection=site, generation=site.generation,
            run_id=run.run_id, status="applied", branch=intent["head_branch"], base_sha=previous,
            head_sha=head).exists():
        return None
    return {"prior_verified_sha": previous, "publish_run_id": run.run_id, "publish_pr_number": number,
            "publish_head_sha": head, "publish_source_sha": previous, "publish_merge_sha": source}


def _registered_recovery(site, prior, deployment):
    """Reuse the verified deployment only for the exact hosted setup that installed it."""
    from .website_verified_setup_publication import receipt

    proof = mapping(mapping(prior.contract.get("verification")).get(model_led.MERGE))
    setup_run_id = proof.get("setup_run_id")
    if (not setup_run_id or deployment.get("setup_run_id") != setup_run_id
            or deployment.get("connection_generation") != site.generation
            or deployment.get("target_id") != prior.target_key
            or deployment.get("source_sha") != prior.source_sha
            or deployment.get("artifact_digest") != proof.get("recipe_sha256")):
        return False
    run = ContentFactoryRun.objects.filter(run_id=setup_run_id, organization_id=site.organization_id,
        workflow="article_system_setup", status="completed", approval_state="approved").first()
    candidate = model_led.candidate_for(run.result) if run else {}
    return bool(run and candidate.get("target_id") == prior.target_key
                and candidate.get("contract_digest") == prior.contract.get("contract_digest")
                and receipt(site, run, merged=True))


def publication_review(site, source, *, target=None, include_tree=False, with_run=False):
    """Observe the merged PR and its tree against the selected verified recipe."""
    from .website_reconciliation import _merge_intent_matches, commit_tree_sha
    from .website_source_sync import read_head

    previous = getattr(site, "verified_sha", "") or ""
    if (site.state != "connected" or not SHA_PATTERN.fullmatch(previous)
            or not isinstance(source, str) or not SHA_PATTERN.fullmatch(source) or source == previous):
        return None
    config = OrganizationContentConfig.objects.filter(website_connection=site, organization_id=site.organization_id).first()
    if not config or not config.default_publish_target_id:
        return None
    prior = site.targets.filter(generation=site.generation, target_key=config.default_publish_target_id,
                                adapter=model_led.ADAPTER, source_sha=previous).first()
    deployment = model_led.deployment_receipt(site, prior) if prior else {}
    if not deployment or not (model_led.enabled(site) or _registered_recovery(site, prior, deployment)):
        return None
    if target is not None:
        def immutable(value):
            return {key: field for key, field in value.items() if key not in {"provisional", "verification"}}
        initial = mapping(mapping(prior.contract.get("verification")).get(model_led.MERGE))
        if (immutable(prior.contract) != immutable(target) or not initial
                or mapping(target.get("verification")).get(model_led.MERGE) != initial):
            return None
    rows = ContentFactoryRun.objects.filter(organization_id=site.organization_id,
        github_repo__iexact=site.github_repo, workflow__in=("publish_article", "article_publish", "publish_bundle"),
        run_request__website_connection_id=str(site.pk), run_request__connection_generation=site.generation,
        result__merge_status="merged", result__publish_merge_intent__source_sha=previous)
    rows = rows.filter(result__merge_sha=source) | rows.filter(result__merge_response__sha=source)
    for run in rows.order_by("-updated_at")[:10]:
        hint = _owned_receipt(site, run, source)
        if hint is None:
            continue
        try:
            response = read_bound_repository(site, f"https://api.github.com/repos/{site.github_repo}/pulls/{hint['publish_pr_number']}")
            response.raise_for_status()
            pull = response.json()
            if not isinstance(pull, dict) or not _merge_intent_matches(site, run, pull, source):
                continue
            tree = commit_tree_sha(site, hint["publish_head_sha"])
            if tree != commit_tree_sha(site, source) or read_head(site) != source:
                continue
        except Exception as exc:
            logger.warning("model_led_publication_review_unavailable connection=%s run_id=%s error_type=%s",
                           site.pk, run.run_id, type(exc).__name__)
            return None
        fresh = rows.filter(pk=run.pk).values("run_request", "result").first()
        if fresh and fresh["run_request"] == run.run_request and fresh["result"] == run.result:
            review = {**hint, "tree_sha": tree} if include_tree else hint
            return (review, run) if with_run else review
    return None
