"""Bind a reviewed site recipe to its GitHub merge and public deployment."""

import hashlib
import json
import re
import secrets
from datetime import timedelta
from html.parser import HTMLParser

from django.conf import settings
from django.utils import timezone

from .activation import mapping
from .website_contract import SHA_PATTERN, WebsiteAuthorityError, evidence_digest


ADAPTER = "site_recipe_v2"
TIER = "agentic"
MERGE = "model_led_setup_merge"
PROVIDER = "model_led_deployment"
ORIGIN = "model_led_deployment"
DIGEST = re.compile(r"[a-f0-9]{64}")
PROOF_ID = re.compile(r"[a-f0-9]{32}")
STAMP_KEYS = {"identity", "source_sha", "pinned", "edited", "proof", "recipe_sha256"}
POINTS = ("builds", "listing_shows", "article_renders", "existing_unchanged")


def enabled(site=None, *, run=None):
    from .website_nested_review import publication_enabled
    from .website_verified_setup_publication import receipt

    return (getattr(settings, "ARTICLES_MODEL_LED_READY_ENABLED", False) is True or publication_enabled(site)
            or bool(run is not None and receipt(site, run, merged=True)))


def ladder_for(result):
    result = mapping(result)
    ladders = [mapping(item.get("setup_ladder")) for item in (result, mapping(result.get("article_system_setup")))]
    values = [ladder for ladder in ladders if ladder]
    if values and values[0].get("tier") == TIER and all(value == values[0] for value in values):
        return values[0]
    return {}


def candidate_for(result):
    return mapping(ladder_for(result).get("candidate_publish_target"))


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def _route(path, *, detail=False):
    path = path.replace("{slug}", "test-slug") if detail and isinstance(path, str) and path.count("{slug}") == 1 else path
    return (isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9._~/-]{1,239}", path)
            and "//" not in path and not {"..", "."}.intersection(path.split("/")))


def review_scope_matches(scope, saved, site):
    """Keep the tenant domain distinct from the authority's rendering origin."""
    from .website_nested_review import scope_for, setup_public_origin

    for key in ("website_connection_id", "connection_generation", "repository_id"):
        if type(scope.get(key)) is not type(saved[key]) or scope[key] != saved[key]:
            return False
    nested = scope_for(site)
    render_scope = setup_public_origin(site) if saved["domain"] == "studionarrm.com" else {}
    public_origin = render_scope.get("origin") or nested.get("origin") or f"https://{saved['domain']}"
    if "public_origin" in scope:
        return scope.get("domain") == saved["domain"] and scope["public_origin"] == public_origin
    # Previous workers used the verified nested host in the domain field.
    # Scope enrollment is repository/branch/app specific and current against
    # the same authority tuple. No aliases are admitted for other sites.
    return (scope.get("domain") == saved["domain"]
            or bool(nested and scope.get("domain") == public_origin.removeprefix("https://")))


def reviewed_base(run, head, site, *, merged=False, review_pending=False):
    """The exact recipe may proceed to merge. Its deployment grants publishing separately."""
    from .website_connections import SETUP_PR_OPEN_STATUSES, contract_for, scoped_run_contract
    from .website_operations import deletion_epoch

    if site is None or site.state != "connected" or run.workflow != "article_system_setup":
        return ""
    from .website_verified_setup_publication import is_recovered, receipt
    recovered = is_recovered(run)
    if recovered and not receipt(site, run, merged=merged):
        return ""
    if not (recovered or enabled(site)):
        from .website_setup_preview import required as visual_required

        if not review_pending or not visual_required(run):
            return ""
    result = mapping(run.result)
    setup = mapping(result.get("article_system_setup"))
    ladder = ladder_for(result)
    saved = scoped_run_contract(run)
    source = saved.get("expected_source_sha")
    allowed = {"merged"} if merged else SETUP_PR_OPEN_STATUSES
    approved = (run.status == "completed" and run.approval_state == "approved"
                and result.get("status") in allowed and setup.get("status") in allowed)
    pending = (review_pending and run.status in {"awaiting_approval", "approval_required", "needs_review"}
               and run.approval_state == "approval_required" and result.get("status") in {"code_review_ready", "preview_ready"}
               and setup.get("status") == result.get("status"))
    if (not (approved or pending)
            or run.organization_id != site.organization_id
            or any(type(saved.get(key)) is not type(value) or saved[key] != value
                   for key, value in contract_for(site).items())
            or saved.get("deletion_epoch", 0) != deletion_epoch(site)
            or result.get("setup_run_id") != run.run_id or setup.get("setup_run_id") != run.run_id
            or not isinstance(head, str) or not SHA_PATTERN.fullmatch(head) or ladder.get("head_sha") != head
            or not isinstance(source, str) or not SHA_PATTERN.fullmatch(source) or ladder.get("source_sha") != source
            or result.get("source_sha") != source or setup.get("source_sha") != source
            or ladder.get("outcome") != "awaiting_review" or ladder.get("counts_as_published") is not False
            or result.get("manual_quality_gate_override") or setup.get("manual_quality_gate_override")):
        return ""
    scope = mapping(ladder.get("review_scope"))
    identity = {"connection": str(site.pk), "generation": site.generation, "repository": site.repository_id,
                "repo": site.github_repo, "branch": site.branch, "app_root": site.app_root}
    if not review_scope_matches(scope, saved, site):
        return ""
    recipe = mapping(ladder.get("recipe"))
    proof = mapping(ladder.get("result_proof"))
    stamped = recipe.get("recipe_sha256")
    declared = proof.get("recipe_sha256")
    target = candidate_for(result)
    routes = mapping(recipe.get("routes"))
    if (recipe.get("kind") != ADAPTER or recipe.get("identity") != identity or recipe.get("source_sha") != source
            or recipe.get("proof") != proof or proof.get("success") is not True or proof.get("findings") != []
            or any(mapping(proof.get("points")).get(point) is not True for point in POINTS)
            or not PROOF_ID.fullmatch(str(proof.get("proof_id") or ""))
            or not DIGEST.fullmatch(str(proof.get("candidate_sha256") or ""))
            or not DIGEST.fullmatch(str(stamped or "")) or not DIGEST.fullmatch(str(declared or ""))
            or target.get("delivery_adapter") != ADAPTER or target.get("kind") != ADAPTER
            or target.get("publish_capability") != "direct"
            or target.get("target_id") != "site-recipe-" + hashlib.sha256(stamped.encode()).hexdigest()[:16]
            or mapping(target.get("registration_strategy")).get("recipe") != recipe
            or mapping(target.get("verification")).get("status") != "awaiting_live_proof"
            or mapping(target.get("live_marker")).get("value") != stamped
            or target.get("route_path") != routes.get("listing") or not _route(routes.get("listing"))
            or target.get("route_template") != routes.get("detail") or not _route(routes.get("detail"), detail=True)
            or "{slug}" not in routes["detail"] or not DIGEST.fullmatch(str(target.get("contract_digest") or ""))):
        return ""
    try:
        return source if (stamped == _digest({key: value for key, value in recipe.items() if key != "recipe_sha256"})
                          and declared == _digest({key: value for key, value in recipe.items() if key not in STAMP_KEYS})) else ""
    except (TypeError, ValueError):
        return ""


def _provider_observed(observation, site, source):
    from .incident_guards import proof_stamp

    now = timezone.now()
    try:
        checked_at = proof_stamp(observation, now=now)
    except (ValueError, TypeError, AttributeError):
        return False
    site_domain = site.organization.domain
    return (type(observation.get("version")) is int and observation["version"] == 1
            and checked_at is not None and now - timedelta(minutes=5) <= checked_at <= now
            and observation.get("provider") == "github_deployments"
            and all(type(observation.get(key)) is int and observation[key] > 0
                    for key in ("deployment_id", "deployment_status_id"))
            and observation.get("source_sha") == source and observation.get("branch") == site.branch
            and observation.get("domain") == site_domain
            and observation.get("url") in {f"https://{site_domain}", f"https://{site_domain}/"})


class _ListingHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.markers = []
        self.indexable = True
        self.document = False
        self.in_head = False

    def handle_starttag(self, tag, attrs):
        if tag == "html":
            self.document = True
        if tag == "head":
            self.in_head = True
        if tag == "meta" and self.in_head:
            attrs = dict(attrs)
            name = str(attrs.get("name") or "").casefold()
            if name == "mlai-artifact-digest":
                self.markers.append(attrs.get("content"))
            if name in {"robots", "googlebot"} and re.search(r"\b(noindex|none)\b", str(attrs.get("content") or ""), re.I):
                self.indexable = False

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False


def observe_deployment(site, target, source):
    """Run public HTTPS checks outside the database lock. An unsettled host remains pending."""
    from .website_live_fetch import fetch_live_route
    from .website_model_led_publication import MERGE as PUBLICATION

    verification = mapping(target.get("verification"))
    candidate = mapping(verification.get(MERGE))
    provider = mapping(verification.get(PROVIDER))
    domain = site.organization.domain
    route = target["route_path"]
    url = f"https://{domain}{route}"
    digest = candidate["recipe_sha256"]
    try:
        body, headers = fetch_live_route(url, domain)
        page = _ListingHTML()
        page.feed(body.decode("utf-8", errors="replace"))
        marker_header = headers.get("x-mlai-artifact-digest")
        marker = ((page.markers == [digest] or not page.markers and marker_header == digest)
                  and marker_header in {None, digest})
        trusted_provider = _provider_observed(provider, site, source)
        if (not page.document or not page.indexable or "html" not in headers.get("content-type", "").casefold()
                or re.search(r"\b(noindex|none)\b", headers.get("x-robots-tag", ""), re.I)
                or not (trusted_provider or marker and PUBLICATION not in verification)):
            return None
        unknown = target["route_template"].replace("{slug}", "mlai-unpublished-" + secrets.token_hex(8))
        for path in (unknown, "/.mlai/site-recipe.json", "/.mlai/articles-ledger.json"):
            fetch_live_route(f"https://{domain}{path}", domain, expected_status=404)
    except WebsiteAuthorityError:
        return None
    return {"status": "passed", "method": ORIGIN, "source_sha": source, "target_id": target["target_id"],
            "connection_generation": site.generation, "public_url": url,
            "contract_digest": target["contract_digest"], "artifact_digest": digest,
            "model_led_listing_verified": True, "model_led_privacy_verified": True,
            "setup_run_id": candidate["setup_run_id"], "proof_id": candidate["proof_id"],
            "provider_verified": trusted_provider,
            "deployment_identity": provider if trusted_provider else {"kind": "public_recipe_marker"},
            "checked_at": timezone.now().isoformat()}


def record_deployment(site, receipt):
    """Save the independent result after the authority and target selection recheck."""
    from .website_connections import contract_for
    from .website_models import WebsiteConnectionOperation
    from .activation import VERIFICATION_MAX_AGE
    from .incident_guards import proof_stamp

    binding = {**contract_for(site), "source_sha": receipt["source_sha"], "target_id": receipt["target_id"],
               "artifact_digest": receipt["artifact_digest"], "contract_digest": receipt["contract_digest"]}
    record, created = WebsiteConnectionOperation.objects.get_or_create(idempotency_key=f"{site.pk}:recipe:{evidence_digest(binding)}",
        defaults={"connection": site, "generation": site.generation, "action": "deployment-verify",
                  "state": "completed", "payload": binding, "receipt": receipt})
    if not created:
        previous = proof_stamp(record.receipt)
        if not previous or previous < timezone.now() - VERIFICATION_MAX_AGE:
            record.receipt = receipt
            record.save(update_fields=["receipt", "updated_at"])


def deployment_operation(site, target):
    """Read the exact backend-owned deployment evidence for a registered recipe."""
    contract = mapping(target.contract)
    proof = mapping(mapping(contract.get("verification")).get(MERGE))
    if not all(proof.get(key) for key in ("recipe_sha256", "setup_run_id", "proof_id")) or not target.source_sha:
        return None
    return site.operations.filter(generation=site.generation, action="deployment-verify", state="completed",
        payload__source_sha=target.source_sha, payload__target_id=target.target_key,
        receipt__source_sha=target.source_sha, receipt__target_id=target.target_key,
        receipt__connection_generation=site.generation,
        receipt__public_url=f"https://{site.organization.domain}{contract.get('route_path')}",
        receipt__method=ORIGIN, receipt__status="passed", receipt__model_led_listing_verified=True,
        receipt__model_led_privacy_verified=True, receipt__contract_digest=contract.get("contract_digest"),
        receipt__artifact_digest=proof["recipe_sha256"], receipt__setup_run_id=proof["setup_run_id"],
        receipt__proof_id=proof["proof_id"]).order_by("-updated_at").first()


def deployment_receipt(site, target):
    return mapping(getattr(deployment_operation(site, target), "receipt", None))


def certified_contract(site, target, source):
    from types import SimpleNamespace
    from .website_connections import contract_for
    from .website_operations import deletion_epoch

    operation = deployment_operation(site, SimpleNamespace(contract=target, source_sha=source, target_key=target["target_id"]))
    return {**target, "provisional": False, "verification": {**mapping(target.get("verification")),
        **contract_for(site), "status": "verified", "source_sha": source, "target_id": target["target_id"],
        "attestation_origin": ORIGIN, "contract_digest": target["contract_digest"], "adapter_id": ADAPTER,
        "operation_id": str(operation.pk), "operation_attempt": 1, "deletion_epoch": deletion_epoch(site),
        "evidence_digest": evidence_digest(operation.receipt), "checked_at": operation.receipt["checked_at"]}}


def verified_target(site, target, *, now=None):
    from .activation import VERIFICATION_MAX_AGE
    from .incident_guards import proof_stamp

    now = now or timezone.now()
    receipt = deployment_receipt(site, target)
    stamp = proof_stamp(receipt, now=now)
    return bool(receipt and stamp and now - VERIFICATION_MAX_AGE <= stamp <= now + timedelta(minutes=5))


def setup_registered(site, candidate):
    from .models import OrganizationContentConfig

    key = candidate.get("target_id")
    if not key or not site.verified_sha or not OrganizationContentConfig.objects.filter(website_connection=site,
            organization_id=site.organization_id, default_publish_target_id=key).exists():
        return False
    row = site.targets.filter(generation=site.generation, source_sha=site.verified_sha, target_key=key,
                              adapter=ADAPTER, verified_at__isnull=False).first()
    return bool(row and row.contract.get("contract_digest") == candidate.get("contract_digest")
                and row.contract.get("registration_strategy") == candidate.get("registration_strategy")
                and verified_target(site, row))


def recheck(config, target):
    """Recheck a pending deployment on Prepare without starting another setup."""
    from .website_connections import contract_for, record_scan_evidence

    site = config.website_connection
    if verified_target(site, target) and target.source_sha == site.verified_sha:
        return deployment_operation(site, target)
    proof = mapping(target.contract.get("verification"))
    merge = mapping(proof.get(MERGE))
    if merge.get("merge_sha") != target.source_sha:
        return None
    candidate = {**target.contract, "provisional": True, "verification": {
        "status": "awaiting_live_proof", "source_sha": target.source_sha, MERGE: merge}}
    record_scan_evidence(site, {**contract_for(site), "expected_source_sha": target.source_sha,
        "source_sha": target.source_sha, "publish_targets": [candidate],
        "default_publish_target_id": config.default_publish_target_id})
    target.refresh_from_db()
    return deployment_operation(site, target) if verified_target(site, target) else None
