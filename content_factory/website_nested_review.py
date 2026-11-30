"""The explicitly enrolled Tthuynh app-folder setup review."""

from types import SimpleNamespace

from django.conf import settings

from .activation import mapping
from .website_contract import SHA_PATTERN, WebsiteAuthorityError
from .website_setup_preview import required


def scope_for(connection):
    """Return the rollout scope only for the current, selected Tthuynh connection."""
    enrolled = str(getattr(settings, "ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS", "") or "")
    domains = {item.strip().lower().rstrip(".") for item in enrolled.split(",")}
    if "tthuynh.com.au" not in domains:
        return {}
    domain = connection.organization.domain
    if (domain != "tthuynh.com.au"
            or not required(SimpleNamespace(domain=domain, workflow="article_system_setup"))
            or connection.github_repo.casefold() != "drsamdonegan/huynh-consulting"
            or connection.repository_id != 1265229176
            or connection.branch != "main" or connection.app_root != "huynh-site"
            or connection.state != "connected"):
        return {}
    return {"app_root": connection.app_root, "branch": connection.branch,
            "origin": "https://www.tthuynh.com.au", "route": "/articles"}


def authorized_scope(connection, action, operation, expected, *, dispatch=False):
    """Apply the pilot to initial owner dispatch and its enrolled workflow only."""
    if action not in {"setup", "preview"}:
        return {}
    scope = scope_for(connection)
    if not scope:
        return {}
    if dispatch and action == "setup" and operation is None:
        return scope
    payload = (operation.payload or {}) if operation and operation.action == "workflow" else {}
    if (payload.get("workflow") == "article_system_setup" and payload.get("nested_model_led_review") == scope
            and SHA_PATTERN.fullmatch(expected) and payload.get("expected_source_sha") == expected):
        return scope
    return {}


def verify_repository(connection, metadata):
    """A matching commit on another branch or repository cannot grant the pilot."""
    if (metadata.get("id") != connection.repository_id or metadata.get("archived") is not False
            or str(metadata.get("full_name") or "").casefold() != connection.github_repo.casefold()
            or metadata.get("default_branch") != connection.branch):
        raise WebsiteAuthorityError("APPLICATION_ROOT_VERIFICATION_REQUIRED", "The selected app-folder review target changed.")


def inventory_run_source(connection, run):
    """Read the exact saved inventory source only from this pilot's completed run."""
    from .website_connections import contract_for, scoped_run_contract
    from .website_discovery import discovery_snapshot

    if (run is None or run.organization_id != connection.organization_id or run.status != "completed"
            or run.workflow != "repo_scan"):
        return None
    scope = contract_for(connection)
    saved = scoped_run_contract(run)
    evidence = mapping(mapping(run.result).get("result"))
    for key, value in scope.items():
        if saved.get(key) != value or evidence.get(key) != value:
            return None
    snapshot = discovery_snapshot(evidence)
    source = snapshot.get("sourceSha")
    if (evidence.get("scan_purpose") == "inventory" and snapshot.get("complete") is True
            and isinstance(source, str) and SHA_PATTERN.fullmatch(source)):
        return source
    return None
