"""Bind an adopted registry's seeded preview and final, seed-free deployment."""

import re
import secrets

from .activation import mapping
from .website_contract import SHA_PATTERN, WebsiteAuthorityError

_MISSING_PREFIX = "mlai-unpublished-"


def _registry_route(contract):
    """Only a reviewed, single-slug registry can use this extra deployment check."""
    seed = mapping(contract.get("seed_detail_proof"))
    route = contract.get("route_path")
    if (contract.get("provisional") is True and contract.get("source") == "adopted"
            and contract.get("kind") == "registry_driven_seo" and contract.get("delivery_adapter") == "registry_entry"
            and mapping(contract.get("verification")).get("attestation_origin") == "setup_merge_carry"
            and seed.get("kind") == "adopted_registry_entry" and seed.get("status") == "browser_verified"
            and isinstance(route, str) and re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", route)
            and contract.get("route_template") == route + "/{slug}"):
        return route
    return ""


def observe_missing_article(contract, domain):
    """Require a real 404 on the deployed route, even if the preview returned a soft 200."""
    route = _registry_route(contract)
    if not route:
        return None
    from .website_live_fetch import fetch_live_route
    path = f"{route}/{_MISSING_PREFIX}{secrets.token_hex(16)}"
    try:
        fetch_live_route(f"https://{domain}{path}", domain, expected_status=404)
    except WebsiteAuthorityError as exc:
        # This is missing publication evidence. A host-lag waiver cannot replace it.
        raise WebsiteAuthorityError("verified_target_required",
            "We couldn't verify that a missing article returns a 404 on your website.", retryable=True) from exc
    return {"kind": "unknown_slug", "path": path, "status": 404}


def _observed_registry_routes(route, receipt):
    observed = receipt.get("verified_routes")
    return (isinstance(observed, list)
        and {"kind": "listing", "path": route, "status": 200} in observed
        and any(isinstance(row, dict) and row.get("kind") == "unknown_slug" and row.get("status") == 404
                and re.fullmatch(fr"{re.escape(route)}/{_MISSING_PREFIX}[0-9a-f]{{32}}", str(row.get("path") or ""))
                for row in observed))


def needs_registry_recheck(contract, receipt):
    """Offer a live recheck for a carried registry with an older listing-only receipt."""
    route = _registry_route(contract)
    return bool(route and not _observed_registry_routes(route, receipt))


def verified_registry_render(contract, result, head, receipt, domain):
    """Resolve a stale provisional stamp only after both render phases and a live 404.

    Called after the approved setup, identical merge tree, any subsequent carries
    and exact current deployment receipt have all been checked. The temporary
    seed must have been listed and rendered before removal on the reviewed head.
    The final preview cannot itself render the removed entry.
    """
    route = _registry_route(contract)
    if not route:
        return False
    check = mapping(result.get("registry_render_check"))
    detail = mapping(check.get("seed_detail_verification"))
    checks = mapping(detail.get("native_checks"))
    strategy = mapping(contract.get("registration_strategy"))
    path = strategy.get("registry_path")
    slug = mapping(contract.get("seed_detail_proof")).get("seed_slug")
    seeded = check.get("seeded_commit_sha")
    nested = mapping(contract.get("contract"))
    return bool(
        nested.get("contract_digest") == contract.get("contract_digest")
        and nested.get("live_marker") == contract.get("live_marker")
        and result.get("build_verified") is True and result.get("browser_verified") is True
        and result.get("publish_targets_browser_verified") is True
        and result.get("registry_render_check_pending") is False
        and check.get("status") == "passed" and check.get("listing_links_entry") is True
        and check.get("final_commit_sha") == head and isinstance(seeded, str)
        and SHA_PATTERN.fullmatch(seeded) and seeded != head
        and path and path == check.get("registry_path") == mapping(strategy.get("adoption")).get("registry_path")
        and isinstance(slug, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", slug) and check.get("slug") == slug
        and check.get("detail_url_path") == f"{route}/{slug}"
        and all(detail.get(k) is True for k in ("success", "route_rendered", "runtime_clean", "h1_ok", "body_marker_present"))
        and all(checks.get(k) is True for k in ("canonical", "assets", "narrow_layout", "wide_layout"))
        and receipt.get("public_url") == f"https://{domain}{route}"
        and _observed_registry_routes(route, receipt)
    )
