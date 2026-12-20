"""Carry a verified setup preview to the identical tree on the selected branch."""

import logging

from django.utils import timezone
from workflow_runs.models import ContentFactoryRun

from . import website_live_verification as live
from . import website_sealed_workflow as sealed
from . import website_source_carry
from .activation import mapping
from .incident_guards import sealed_contract
from .models import OrganizationContentConfig
from .website_connections import (
    _verified_setup_run_base, authority_guard, contract_for, observed_source_sha,
    require_unlocked_remote_call, scoped_run_contract,
)
from .website_contract import SHA_PATTERN, evidence_digest
from .website_hosted_build import enabled as hosted
from .website_models import WebsiteConnectionTarget
from .website_operations import deletion_epoch
from .website_publishing_inputs import has_candidate
from .website_reconciliation import commit_tree_sha

logger = logging.getLogger(__name__)


def _reviewed_target(run, website, selected_key):
    """Read only this setup's own default, exact render and original consent."""
    result = mapping(run.result)
    request = scoped_run_contract(run)
    # V1 projects the reviewed destination inside article_system_setup.
    # Legacy results keep it at the root. Require one complete, consistent
    # pair from this run, never a guess from the current target list.
    setup = mapping(result.get("article_system_setup"))
    fields = ("default_publish_target_id", "route_path")
    if any(field in result and field in setup and result[field] != setup[field] for field in fields):
        return None
    destination = result if all(field in result for field in fields) else setup
    key = destination.get("default_publish_target_id")
    merge_receipt = mapping(result.get("merge_response"))
    head = result.get("branch_commit_sha")
    merge = result.get("merge_sha") or merge_receipt.get("sha")
    pull = mapping(merge_receipt.get("pull"))
    if (not isinstance(key, str) or not key or selected_key and selected_key != key
            or not all(isinstance(sha, str) and SHA_PATTERN.fullmatch(sha) for sha in (head, merge))
            or result.get("merge_status") != "merged" or result.get("status") != "merged"
            or merge_receipt.get("sha", merge) != merge
            or (pull and (pull.get("merge_commit_sha") != merge or pull.get("head_sha") != head))
            or request.get("website_connection_id") != str(website.pk)
            or request.get("connection_generation") != website.generation
            or request.get("repository_id") != website.repository_id
            or request.get("branch") != website.branch or request.get("app_root", "") != website.app_root
            or request.get("deletion_epoch", 0) != deletion_epoch(website)
            or run.github_repo.casefold() != website.github_repo.casefold()
            or run.domain.casefold() != website.organization.domain.casefold()):
        return None
    targets = result.get("publish_targets")
    if not isinstance(targets, list):
        return None
    matches = [row for row in targets if isinstance(row, dict) and row.get("target_id") == key]
    if len(matches) != 1:
        return None
    contract = matches[0]
    route = live.listing_route(contract)
    reviewed_route = destination.get("route_path")
    if (not route.startswith("/") or route.startswith("//") or not isinstance(reviewed_route, str)
            or route.rstrip("/") != reviewed_route.rstrip("/") or not sealed_contract(contract)
            or has_candidate(contract) or contract.get("supported") is False
            or contract.get("publish_capability") not in {"direct", "hook"}
            or not contract.get("delivery_adapter") or contract["delivery_adapter"] == "custom_contract_v1"
            or not _verified_setup_run_base(run, head, website, merged=True)):
        return None
    return head, merge, contract


def _adopt_merged_setup(op, website, source):
    """Link this preparation to MLAI's own setup merge at the observed head, once.

    A push webhook can arrive before the setup run records its merge commit.
    The push is then treated as an outside change and preparation is never
    told which setup merged (TalaThrive, 27 Nov 2026: setup run 78773166 was
    approved and merged as ff9b37b5, but its preparation stayed on "Waiting for
    articles build and render proof"). This uses only the saved-merge rule of
    ``website_reconciliation._find_owned_merge``: an approved, completed setup
    run of this connection generation that recorded ``source`` as its merge
    commit. The link is saved on the running preparation before any proof is
    carried, so the locked re-check below sees it.
    """
    from .website_models import WebsiteConnectionOperation
    run = (ContentFactoryRun.objects.filter(organization_id=website.organization_id,
        github_repo__iexact=website.github_repo, workflow="article_system_setup", status="completed",
        approval_state="approved", run_request__website_connection_id=str(website.pk),
        run_request__connection_generation=website.generation, result__merge_status="merged",
        result__merge_sha=source).order_by("-updated_at").first())
    if run is None:
        return ""
    receipt = {**mapping(op.receipt), "merged_setup_run_id": run.run_id}
    linked = WebsiteConnectionOperation.objects.filter(pk=op.pk, action="prepare", state="running",
        attempts=op.attempts, generation=website.generation).update(receipt=receipt)
    if linked != 1:
        return ""
    op.receipt = receipt
    return run.run_id


def carry_setup_merge_proof(op, config, target):
    """Prepare a build-proven target. The live verifier owns connection readiness."""
    website = config.website_connection
    if (not website_source_carry.enabled() or not live.selected(website.organization)
            or hosted(website) or sealed.required(website, target) or website.state != "connected"
            or op.generation != website.generation or website.app_root):
        return target
    source = observed_source_sha(website)
    if not source or (target and target.source_sha == source and live.build_proof(target)):
        return target
    run_id = op.receipt.get("merged_setup_run_id") or _adopt_merged_setup(op, website, source)
    runs = ContentFactoryRun.objects.filter(run_id=run_id, organization_id=website.organization_id,
        workflow="article_system_setup", status="completed", approval_state="approved",
        run_request__website_connection_id=str(website.pk), run_request__connection_generation=website.generation)
    run = runs.first()
    candidate = _reviewed_target(run, website, config.default_publish_target_id) if run else None
    if not candidate or candidate[1] != source:
        return target
    head, merge, contract = candidate
    # Squash merges can have identical trees while a three-dot comparison
    # reports changes from the common ancestor. Read both exact tree objects.
    require_unlocked_remote_call()
    try:
        head_tree = commit_tree_sha(website, head)
        if head_tree != commit_tree_sha(website, merge):
            return target
    except Exception as exc:
        from .website_github_failure import github_failure
        raise github_failure(exc, legacy_code="github_source_unavailable",
            legacy_message="GitHub could not verify the merged setup files.", legacy_retryable=True, source=True) from exc

    missing = missing_target_files(website, merge, contract)
    if missing:
        # The reviewed target would publish into files the merged source does
        # not have (MLAI setup 3d5f4aaa, 11 Dec 2026: a connect-existing setup
        # that only edited the listing was given app/registry.ts and
        # app/{slug}.tsx; the site's registry is app/articles/registry.ts).
        # Carrying it would mark the website Ready and the first article would
        # be written to the wrong files, so the proof is not carried.
        logger.warning("setup_merge_carry_refused website=%s run=%s reason=target_files_missing missing=%s",
            website.pk, run_id, ",".join(missing[:5]))
        return target

    binding = {**contract_for(website), "expected_source_sha": merge,
        "configuration_revision": website.configuration_version, "operation_id": str(op.pk),
        "operation_attempt": op.payload.get("attempt", 1), "deletion_epoch": deletion_epoch(website)}
    with authority_guard(binding, action="read", require_current_head=True) as current:
        active = current.operations.select_for_update().filter(pk=op.pk, action="prepare", state="running",
            attempts=op.attempts, receipt__merged_setup_run_id=run_id).exists()
        if not active or current.state != "connected" or observed_source_sha(current) != merge:
            return None
        run = runs.select_for_update().first()
        saved = OrganizationContentConfig.objects.select_for_update().get(website_connection=current)
        if not run or _reviewed_target(run, current, saved.default_publish_target_id) != candidate:
            return None
        key = contract["target_id"]
        locked = current.targets.select_for_update().filter(generation=current.generation, target_key=key).first()
        if sealed.required(current, locked) or (locked and live.build_proof(locked) and locked.source_sha == merge):
            return locked
        if locked is None:
            locked = WebsiteConnectionTarget(connection=current, generation=current.generation, target_key=key)
        locked.adapter = contract.get("delivery_adapter") or ""
        locked.adapter_version = contract.get("adapter_version") or ""
        locked.source_sha = merge
        locked.verified_at = timezone.now()
        locked.contract = {**contract, "verification": {**mapping(contract.get("verification")),
            "status": "passed", "source_sha": merge, "attestation_origin": "setup_merge_carry",
            "carried_from": head, "setup_run_id": run_id, "source_tree_sha": head_tree}}
        locked.capabilities = {"publishingReady": True}
        locked.save()
        return locked


# Files a React/registry target edits on every publish. Each must exist at the
# merged source before a setup's target may be carried there.
SUPPORT_FILE_FIELDS = ("registry_path", "seo_config_path", "author_registry_path", "author_alias_path")


def target_support_files(contract):
    """The fixed repository files ``contract`` writes into on publish (registry, SEO config, authors)."""
    registration = mapping(mapping(contract).get("registration_strategy"))
    paths = {str(registration.get(field) or "").strip().strip("/") for field in SUPPORT_FILE_FIELDS}
    return sorted(path for path in paths if path and "{" not in path and ".." not in path.split("/"))


def missing_target_files(website, sha, contract):
    """The support files of ``contract`` absent from ``sha``'s tree, or ``[]``.

    One recursive tree read of the exact merged commit. A tree GitHub reports
    as truncated cannot prove absence, so it returns ``[]`` and the earlier
    checks stand; an unreadable tree raises the usual transient GitHub failure.
    """
    paths = target_support_files(contract)
    if not paths:
        return []
    from integrations.services.github_connections import read_bound_repository
    require_unlocked_remote_call()
    try:
        response = read_bound_repository(website, f"https://api.github.com/repos/{website.github_repo}/git/trees/{sha}?recursive=1")
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        from .website_github_failure import github_failure
        raise github_failure(exc, legacy_code="github_source_unavailable",
            legacy_message="GitHub could not verify the merged setup files.", legacy_retryable=True, source=True) from exc
    if not isinstance(data, dict) or data.get("truncated") is not False or not isinstance(data.get("tree"), list):
        return []
    present = {str(item.get("path")) for item in data["tree"] if isinstance(item, dict) and item.get("type") == "blob"}
    return [path for path in paths if path not in present]


def _row_current(website, target):
    """Whether ``target`` (the current-generation row) is the website's verified, Ready target now."""
    if target is None or not isinstance(getattr(target, "contract", None), dict) or not website.verified_sha:
        return False
    if target.source_sha != website.verified_sha or not mapping(getattr(target, "capabilities", None)).get("publishingReady"):
        return False
    if not mapping(getattr(website, "capabilities", None)).get("publishingReady"):
        return False
    if any(mapping(item).get("code") == "repository_source_changed" for item in getattr(website, "blockers", None) or []):
        # A withdrawn carry (or an unverified push) locks the row until a fresh check.
        return False
    from . import website_model_led_setup as model_led
    if target.contract.get("delivery_adapter") == model_led.ADAPTER:
        return model_led.verified_target(website, target)
    if target.contract.get("delivery_adapter") == "custom_contract_v1" or sealed.required(website, target):
        # Custom and sealed targets keep the proof verification itself cached.
        return False
    carried = mapping(target.capabilities).get("proofCarriedFrom")
    return not carried or website_source_carry.carriable(website, target)


def project_from_row(config):
    """The worker's target list, derived from the current-generation target row (plan B13).

    ``config.publish_targets`` is only a cache: verification writes the row and
    the cache together, but a push that carries the proof forward
    (``website_source_carry.apply_carry``) moves only the row, so the cache kept
    the old commit and the worker refused a site the founder was told is Ready.
    When the selected default's row is verified at the website's current
    verified commit and Ready (no source lock, not custom or sealed, a carried
    row only when still carriable), its contract replaces the cached entry;
    otherwise the cache is returned unchanged.
    """
    targets = config.publish_targets
    key = config.default_publish_target_id
    website = config.website_connection
    if (not key or website is None or website.state != "connected"
            or website.organization_id != config.organization_id):
        return targets
    rows = list(targets or [])
    indexes = [index for index, row in enumerate(rows) if mapping(row).get("target_id") == key]
    if len(indexes) > 1:
        return targets
    target = website.targets.filter(generation=website.generation, target_key=key).first()
    if not _row_current(website, target) or target.contract.get("target_id", key) != key:
        return targets
    contract = {**target.contract, "target_id": key}
    if indexes and rows[indexes[0]] == contract:
        return targets
    if indexes:
        rows[indexes[0]] = contract
    else:
        rows.append(contract)
    return rows


def worker_publish_targets(config):
    """Project the worker's targets from the target row, and a carried setup proof from backend evidence."""
    cached = config.publish_targets
    projected = targets = project_from_row(config)
    key = config.default_publish_target_id
    matches = [row for row in targets or [] if mapping(row).get("target_id") == key]
    if not key or len(matches) != 1:
        return targets
    selected = matches[0]
    build = mapping(selected.get("verification"))
    if build.get("attestation_origin") != "setup_merge_carry":
        return targets
    resolved = _project_setup_target(config, selected)
    if resolved is None:
        return cached
    return [resolved if row is selected else row for row in projected]


def _project_setup_target(config, selected):
    """Derive a worker proof from the current default and the approved setup."""
    build = mapping(selected.get("verification"))
    key = config.default_publish_target_id
    if not key or build.get("attestation_origin") != "setup_merge_carry":
        return None
    website = config.website_connection
    if (website.state != "connected" or website.organization_id != config.organization_id
            or not website.verified_sha or observed_source_sha(website) != website.verified_sha):
        return None
    target = website.targets.filter(generation=website.generation, target_key=key).first()
    if target is None or target.contract != selected or not live.accepted(website, target):
        return None
    setup = ContentFactoryRun.objects.filter(
        run_id=build.get("setup_run_id"), organization_id=website.organization_id,
        workflow="article_system_setup", status="completed", approval_state="approved",
    ).first()
    reviewed = _reviewed_target(setup, website, key) if setup else None
    scope = contract_for(website)
    source = target.source_sha
    digest = selected.get("contract_digest")
    adapter = selected.get("delivery_adapter")
    carried = None
    if reviewed and reviewed[:2] != (build.get("carried_from"), source):
        # A founder push that left the setup files alone carried this proof
        # forward (website_source_carry.apply_carry). Accept it only for a
        # carriable target, along a chain of carries the backend recorded.
        carried = _carried_chain(website, target, merge_sha=reviewed[1], build=build)
        if carried is None:
            return None
    if (not reviewed
            or not SHA_PATTERN.fullmatch(str(build.get("source_tree_sha") or ""))
            or adapter != target.adapter
            or any(selected.get(field) != value for field, value in reviewed[2].items()
                   if field not in {"verification", "live_verification"})):
        return None

    binding = {**scope, "source_sha": source, "target_id": key, "contract_digest": digest, "method": live.METHOD}
    operation = website.operations.filter(
        idempotency_key=f"{website.pk}:live-url:{evidence_digest(binding)}",
        generation=website.generation, action="deployment-verify", state="completed",
    ).first()
    receipt = mapping(operation.receipt) if operation else {}
    if (not operation or operation.payload != binding or receipt.get("status") != "passed"
            or receipt.get("attestation_origin") != live.ORIGIN
            or any(receipt.get(field) != binding[field] for field in (
                "source_sha", "target_id", "contract_digest", "connection_generation", "method",
            ))
            or receipt.get("artifact_digest") != live.artifact_digest(selected)
            or receipt.get("public_url") != live.live_proof(target).get("public_url")):
        return None

    # This completed synchronous observation has a single execution attempt.
    evidence = {"binding": binding, "build": build, "deployment": receipt}
    if carried is not None:
        evidence["carried"] = carried
    proof = {**build, **scope, "target_id": key, "adapter_id": adapter,
        "operation_id": str(operation.pk), "operation_attempt": 1, "deletion_epoch": deletion_epoch(website),
        "contract_digest": digest, "evidence_digest": evidence_digest(evidence)}
    resolved = {**selected, "verification": proof}
    if selected.get("provisional"):
        from .website_registry_verification import verified_registry_render
        if (not _row_current(website, target) or not verified_registry_render(
                selected, mapping(setup.result), reviewed[0], receipt, website.organization.domain)):
            return None
        # Keep the reviewed setup and stored contract immutable. Recompute this
        # on every read, so a withdrawn carry or missed deployment blocks again.
        resolved.pop("provisional")
    return resolved


def provisional_target_pending(config, target):
    """A provisional default is usable only with a current worker projection."""
    if not mapping(getattr(target, "contract", None)).get("provisional"):
        return False
    if (not config or not getattr(config, "website_connection", None)
            or config.website_connection_id != target.connection_id
            or config.website_connection.generation != target.generation
            or config.default_publish_target_id != target.target_key
            or target.contract.get("target_id") != target.target_key):
        return True
    matches = [row for row in config.publish_targets or [] if mapping(row).get("target_id") == target.target_key]
    return len(matches) > 1 or _project_setup_target(config, target.contract) is None


# Pushes a carried setup-merge proof may follow before it needs a fresh setup
# proof. Read in one bounded query, so a busy repository does not fall off its
# projection after a handful of pushes.
MAX_CARRIED_PUSHES = 500
# A carry link whose own re-check never ran to the end because a newer push
# moved the branch on (``_process_source_reverification`` cancels it as
# superseded with the ``website_source_changed`` code).
SUPERSEDED_LINK = ("cancelled", "superseded", "website_source_changed")


def _carried_chain(website, target, *, merge_sha, build):
    """The backend-recorded carries from the reviewed setup merge to ``target``'s head, or None.

    Publish safety (plan A13): this loosens the setup-merge proof from the exact
    merge commit to a later head, so it holds only when all of these do:

    - the target is carriable (MLAI's own build proof and Ready-on-merge; never a
      target that needs sealed version-3 proof, ``website_source_carry.carriable``);
    - the connection holds no source-changed lock (a withdrawn carry sets it);
    - every step from the head back to the merge is a push this backend carried
      itself (a founder push, or MLAI's own article merge): the source-reverify
      operation of this generation for that head records ``carried_from``. The
      current head's own re-check passed; an older step either passed or was
      superseded by the next push. A re-check that failed (``needs_attention``)
      breaks the chain, as the 72-hour withdrawal does.

    The caller still requires the live-URL proof and its deployment receipt at the
    current head, so the worker's proof stays bound to an operation at that source.
    """
    from .website_models import WebsiteConnectionOperation
    source = str(target.source_sha or "")
    if (not website_source_carry.carriable(website, target) or sealed.required(website, target)
            or not SHA_PATTERN.fullmatch(source) or source == merge_sha
            or any(mapping(item).get("code") == "repository_source_changed" for item in website.blockers or [])
            or build.get("source_sha") != source
            or mapping(target.capabilities).get("proofCarriedFrom") != build.get("carried_from")):
        return None
    prefix = f"{website.pk}:source-reverify:{website.generation}:"
    links = {}
    for link in (WebsiteConnectionOperation.objects.filter(connection_id=website.pk, generation=website.generation,
            action="source-reverify", idempotency_key__startswith=prefix).order_by("-created_at", "-pk")
            .only("pk", "idempotency_key", "state", "payload", "receipt")[:MAX_CARRIED_PUSHES + 1]):
        sha = link.idempotency_key[len(prefix):]
        if SHA_PATTERN.fullmatch(sha):
            links.setdefault(sha, link)
    chain, current, seen = [], source, {source}
    for _ in range(MAX_CARRIED_PUSHES):
        link = links.get(current)
        payload, receipt = mapping(link.payload) if link else {}, mapping(link.receipt) if link else {}
        previous = str(payload.get("carried_from") or "")
        passed = link is not None and link.state == "completed" and receipt.get("status") == "verified"
        superseded = (link is not None and current != source
            and (link.state, receipt.get("status"), receipt.get("code")) == SUPERSEDED_LINK)
        if (not (passed or superseded) or payload.get("source_sha") != current
                or not SHA_PATTERN.fullmatch(previous) or previous in seen and previous != merge_sha):
            return None
        if current == source and previous != build.get("carried_from"):
            return None
        chain.append({"source_sha": current, "carried_from": previous, "operation_id": str(link.pk)})
        if previous == merge_sha:
            return chain
        seen.add(previous)
        current = previous
    return None
