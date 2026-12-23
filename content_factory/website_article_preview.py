"""Founder page selection is scoped to one checked website, never a publication grant."""

import re

from .website_article_page import route
from .website_contract import SHA_PATTERN, WebsiteAuthorityError
from .website_goal import mapping


def _route(item):
    if isinstance(item, dict):
        meta = mapping(item.get("metadata"))
        item = item.get("route") or meta.get("route_path") or meta.get("listing_route_path")
    path = route(item)
    if path and not re.search(r"[\x00-\x1f\x7f{}\[\]:*]|//", path):
        return path


def preview_choice(discovery, *, stale=False):
    """Report absence only from positive, current inventory evidence."""
    data = mapping(discovery)
    source = data.get("sourceSha")
    if (stale or data.get("complete") is not True or not isinstance(source, str)
            or not SHA_PATTERN.fullmatch(source) or not source.strip("0")):
        return None
    resolution = mapping(data.get("resolution"))
    state = resolution.get("existence_state")
    ranked = mapping(resolution.get("ranked_candidates"))
    raw = ranked.get("listing_surface_candidates") or resolution.get("listing_surface_candidates") or []
    listings = [resolution.get("listing_surface")] if resolution.get("listing_surface") else []
    if not isinstance(raw, list):
        return None
    listings.extend(raw[:128])
    routes = []
    candidates = data.get("candidates")
    for row in candidates[:128] if isinstance(candidates, list) else []:
        if not isinstance(row, dict):
            continue
        if (row.get("candidate_group") == "listing_surface_candidates"
                or row.get("kind") in ("article_listing", "listing_surface")):
            listings.append(row)
        if path := _route(row):
            routes.append(path)
    valid = list(dict.fromkeys(path for item in listings if (path := _route(item))))
    if valid and (state == "confirmed" or (state == "ambiguous" and len(valid) > 1)):
        mode = "existing"
    elif state == "missing" and not listings:
        mode = "none"
    else:
        mode = "unknown"
    return {"version": 1, "sourceSha": source, "mode": mode, "candidates": valid[:8],
        "occupied": list(dict.fromkeys(routes))}


def checked_selection(value, discovery, *, connection=None):
    """Validate the displayed selection again before reserving or dispatching work."""
    choice = preview_choice(discovery)
    if (not choice or not isinstance(value, dict) or set(value) != {"version", "mode", "route", "source_sha"}
            or type(value["version"]) is not int or value["version"] != 1
            or value["source_sha"] != choice["sourceSha"] or value["mode"] != choice["mode"]):
        raise WebsiteAuthorityError("website_configuration_changed", "Check your website again before choosing a page.")
    if connection is not None:
        from .website_connections import observed_source_sha
        head = observed_source_sha(connection)
        if head and head != value["source_sha"]:
            raise WebsiteAuthorityError("website_configuration_changed", "Your website changed. Check it again.")
        for key, attr in (("repositoryId", "repository_id"), ("githubRepo", "github_repo"),
                          ("branch", "branch"), ("appRoot", "app_root")):
            actual = discovery.get(key)
            if actual and str(actual) != str(getattr(connection, attr, "")):
                raise WebsiteAuthorityError("website_configuration_changed", "The checked website changed. Check it again.")
    path = value["route"]
    if choice["mode"] == "existing" and path in choice["candidates"]:
        return value
    if (choice["mode"] == "none" and isinstance(path, str) and len(path) <= 128
            and re.fullmatch(r"/[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)*", path)
            and _route(path) == path and path.split("/")[1] not in {"admin", "api", "auth", "login", "logout"}
            and path not in (item.casefold() for item in choice["occupied"])):
        return value
    raise WebsiteAuthorityError("website_prepare_blocked", "Choose an available articles page on this website.", status=422)


def reserve_selection(current, expected, target, consent):
    """Server-owned inventory pins the path, generation and source under the connection lock."""
    from .website_discovery import current_inventory
    if (target != "ready" or consent is not None or
            str(expected.get("configuration_revision")) != str(current.configuration_version)):
        raise WebsiteAuthorityError("website_prepare_blocked", "Refresh your page choice before creating a preview.")
    inventory = current_inventory(current)
    return checked_selection(expected["article_preview"], inventory, connection=current)


def preview_answers(selection, connection):
    """Seal a review-only, zero-debit choice when this organisation uses the consent protocol."""
    from .website_setup_consent import enabled, verification_mode
    if not enabled(connection.organization_id):
        return None
    return {"version": 1, "publish_mode": "review", "page_policy": "explicit",
        "page_mode": selection["mode"], "page_route": selection["route"],
        "ci_mode": verification_mode(connection.organization),
        "billing": {"policy": "deferred", "accepted": False, "expected_points": 0}}
