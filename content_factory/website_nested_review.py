"""Review scopes for enrolled sites with a website inside a shared repository."""

import re

from django.conf import settings

from .activation import mapping
from .website_contract import SHA_PATTERN, WebsiteAuthorityError
from .website_setup_preview import explicitly_enrolled


# Identity is verified separately from selecting a site for the visual rollout.
# Each entry binds repository ID, full name, default branch, folder and origin.
_TTHUYNH_FIXTURE = "founder-fixture-tthuynh-staging.mlai.au"
_TTHUYNH_FIXTURE_FLAG = "ARTICLES_TTHUYNH_FIXTURE_NESTED_REVIEW_ENABLED"
_REVIEW_SITES = {
    "tthuynh.com.au": (1265229176, "drsamdonegan/huynh-consulting", "main", "huynh-site", "https://www.tthuynh.com.au"),
    "stolenminutes.app": (1421608843, "pranavugore/stolen-minutes", "main", "website", "https://stolenminutes.app"),
    _TTHUYNH_FIXTURE: (1479907582, "mlai-adapter-fixtures/mlai-articles-fixture-cohort-tthuynh-20261201", "main", "huynh-site",
                       f"https://{_TTHUYNH_FIXTURE}"),
}


def setup_public_origin(connection):
    """Bind the Studio redirect to its enrolled source for setup rendering."""
    if getattr(connection, "state", None) != "connected" or connection.organization.domain != "studionarrm.com":
        return {}
    if (not explicitly_enrolled(connection.organization.domain)
            or connection.repository_id != 1425348659
            or connection.github_repo.casefold() != "pranavugore/studionarrm"
            or connection.branch != "main" or connection.app_root != ""):
        return {}
    return {"origin": "https://studionaarm.com", "branch": connection.branch, "app_root": "", "route": "/articles"}


def scope_for(connection):
    """Return a review scope only for an enrolled, currently selected repository and folder."""
    if getattr(connection, "state", None) != "connected":
        return {}
    domain = connection.organization.domain
    configured = _REVIEW_SITES.get(domain)
    if not configured or not explicitly_enrolled(domain):
        return {}
    selected = (connection.repository_id, connection.github_repo.casefold(), connection.branch, connection.app_root)
    if selected != configured[:4]:
        return {}
    if domain == _TTHUYNH_FIXTURE and not _selected_test_fixture(connection):
        return {}
    return {"app_root": connection.app_root, "branch": connection.branch,
            "origin": configured[4], "route": "/articles"}


def _selected_test_fixture(connection):
    """Require the persisted marker on the organization still selecting this fixture."""
    if (getattr(settings, _TTHUYNH_FIXTURE_FLAG, False) is not True
            or type(connection.repository_id) is not int):
        return False
    from .founder_test_orgs import marker_from_strategy
    from .models import OrganizationContentConfig

    strategy = (OrganizationContentConfig.objects
                .filter(organization_id=connection.organization_id, website_connection_id=connection.pk)
                .values_list("pillar_strategy", flat=True).first())
    return marker_from_strategy(strategy) is not None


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


def publication_enabled(connection):
    """Allow the app-folder pilot to opt in to publication independently."""
    if (getattr(settings, _TTHUYNH_FIXTURE_FLAG, False) is True
            and connection and connection.organization.domain == _TTHUYNH_FIXTURE):
        return bool(scope_for(connection))
    return bool(getattr(settings, "ARTICLES_TTHUYNH_SETUP_PUBLISH_ENABLED", False) is True
                and connection and connection.organization.domain == "tthuynh.com.au"
                and scope_for(connection))


def deployment_status(connection, run):
    """Show the public URL only after the exact setup becomes the verified target."""
    from .website_model_led_setup import candidate_for, setup_registered

    scope = scope_for(connection) if connection else {}
    result = mapping(run.result)
    if not scope or result.get("status") != "merged":
        return {}
    if not setup_registered(connection, candidate_for(result)):
        return {"setup_deployment_status": "awaiting_deployment"}
    return {"setup_deployment_status": "verified", "setup_public_url": scope["origin"] + scope["route"]}


def verified_article_target(connection, target):
    """Allow this app's recipe adapter after independent live target verification."""
    from .website_model_led_setup import ADAPTER, verified_target

    if (not publication_enabled(connection) or not target or target.adapter != ADAPTER
            or target.source_sha != connection.verified_sha or not target.verified_at):
        return False
    contract = mapping(target.contract)
    recipe = mapping(mapping(contract.get("registration_strategy")).get("recipe"))
    identity = mapping(recipe.get("identity"))
    return bool(identity == {"connection": str(connection.pk), "generation": connection.generation,
        "repository": connection.repository_id, "repo": connection.github_repo, "branch": connection.branch,
        "app_root": connection.app_root}
        and str(contract.get("route_path", "")).rstrip("/") == scope_for(connection)["route"]
        and verified_target(connection, target))


def approved_candidate(connection, run):
    """Return the exact base and head for an approved app-folder directory."""
    from .website_connections import setup_pr_open
    from .website_model_led_setup import candidate_for, reviewed_base
    from .website_setup_preview import merge_allowed, retained

    if not publication_enabled(connection) or not setup_pr_open(run) or not merge_allowed(run):
        return None
    preview = retained(run.result)
    head = preview.get("candidate_sha")
    source = reviewed_base(run, head, connection)
    candidate = candidate_for(run.result)
    if (not source or preview.get("source_sha") != source
            or str(candidate.get("route_path", "")).rstrip("/") != scope_for(connection)["route"]):
        return None
    return source, head


def verify_publication_pull(connection, run, pull, number):
    """Bind an unmerged PR to the reviewed base, head and this repository."""
    revision = approved_candidate(connection, run)
    base, head = mapping(pull.get("base")), mapping(pull.get("head"))
    result = mapping(run.result)
    setup = mapping(result.get("article_system_setup"))
    branch = result.get("branch_name") or setup.get("branch_name")
    if (not revision or type(number) is not int
            or type(pull.get("number")) is not int or pull["number"] != number
            or pull.get("state") != "open" or pull.get("merged") is not False
            or pull.get("html_url") != f"https://github.com/{connection.github_repo}/pull/{number}"
            or (base.get("sha"), head.get("sha")) != revision
            or base.get("ref") != connection.branch or not branch or head.get("ref") != branch
            or any(mapping(side.get("repo")).get("id") != connection.repository_id for side in (base, head))):
        raise WebsiteAuthorityError("setup_verification_required", "The website pull request no longer matches the approved directory.")


def verify_publication_files(connection, files):
    """Refuse unexpected changes outside the nested site and its two control files."""
    from .website_contract import safe_repository_path

    metadata = {".mlai/site-recipe.json", ".mlai/articles-ledger.json"}
    prefix = connection.app_root + "/"
    if not isinstance(files, list) or not 1 <= len(files) < 100:
        raise WebsiteAuthorityError("setup_verification_required", "The full directory change could not be verified.")
    for item in files:
        row = mapping(item)
        paths = [row.get("filename")]
        if row.get("status") == "renamed" or "previous_filename" in row:
            paths.append(row.get("previous_filename"))
        if any(not isinstance(path, str) or safe_repository_path(path) != path
               or (not path.startswith(prefix) and path not in metadata) for path in paths):
            raise WebsiteAuthorityError("setup_verification_required", "The approved directory change includes files outside the selected website.")


def verify_repository(connection, metadata):
    """A matching commit on another branch or repository cannot grant the pilot."""
    if (metadata.get("id") != connection.repository_id or metadata.get("archived") is not False
            or str(metadata.get("full_name") or "").casefold() != connection.github_repo.casefold()
            or metadata.get("default_branch") != connection.branch):
        raise WebsiteAuthorityError("APPLICATION_ROOT_VERIFICATION_REQUIRED", "The selected app-folder review target changed.")


def inventory_run_source(connection, run, *, for_setup=False, allow_setup_scan=False):
    """Corroborate the completed scan against both saved consent and its result."""
    from .website_connections import contract_for, scoped_run_contract
    from .website_discovery import discovery_snapshot

    if (run is None or run.organization_id != connection.organization_id or run.status != "completed"
            or run.workflow != "repo_scan"):
        return None
    scope = contract_for(connection)
    from .run_ownership import RunOwnershipConflict
    try:
        saved = scoped_run_contract(run)
    except (RunOwnershipConflict, WebsiteAuthorityError):
        return None
    evidence = mapping(mapping(run.result).get("result"))
    inventory = mapping(evidence.get("repository_inventory"))
    for key, value in scope.items():
        for row in (saved, evidence, inventory):
            if row is inventory and key not in row:
                continue
            actual = row.get(key)
            if type(actual) is not type(value) or (
                    actual.casefold() != value.casefold() if key == "github_repo" else actual != value):
                return None
    if for_setup:
        # Discovery alone is sufficient for display. The worker must also be
        # able to open the completed scan and use its original source.
        source = inventory.get("source_sha") or inventory.get("repo_head_sha")
        if (evidence.get("scan_complete") is not True or inventory.get("discovery_complete") is not True
                or not isinstance(source, str) or not SHA_PATTERN.fullmatch(source) or source != source.lower()
                or any(row.get(key) and row[key] != source for row in (inventory, evidence)
                       for key in ("repo_head_sha", "source_sha", "commit_sha"))):
            return None
        if allow_setup_scan and saved.get("scan_purpose") == evidence.get("scan_purpose") == "setup":
            return source
        if evidence.get("scan_scope") != "inventory" or saved.get("scan_purpose") not in (None, "inventory"):
            return None
    snapshot = discovery_snapshot(evidence)
    source = snapshot.get("sourceSha")
    if (evidence.get("scan_purpose") == "inventory" and snapshot.get("complete") is True
            and isinstance(source, str) and SHA_PATTERN.fullmatch(source)):
        return source
    return None


# Same single path component as Content Factory's harness.setup_inventory.valid_scan_id.
_SCAN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}")


def setup_inventory_id(connection, requested_id, request_key):
    """Bind an owner setup to a worker scan, never to a config fingerprint."""
    if connection is None or (connection.app_root and not scope_for(connection)):
        return requested_id
    from workflow_runs.models import ContentFactoryRun
    from .website_connections import contract_for
    from .website_contract import SetupSourceScanRequired
    from .website_hosted_build import current_setup_scan_source

    config_ref = requested_id.startswith("config:")
    if requested_id and not config_ref and not _SCAN_ID.fullmatch(requested_id):
        raise SetupSourceScanRequired()
    if request_key:
        # A redelivery of the same setup must use its originally reserved scan,
        # even if a newer inventory has since been observed for the same source.
        saved = connection.operations.filter(
            generation=connection.generation, action="workflow", payload__workflow="article_system_setup",
            idempotency_key=f"{connection.pk}:workflow:{request_key}").values_list(
                "payload__source_scan_run_id", flat=True).first()
        if isinstance(saved, str) and saved:
            if not _SCAN_ID.fullmatch(saved) or (requested_id and not config_ref and saved != requested_id):
                raise SetupSourceScanRequired()
            return saved
    source = current_setup_scan_source(connection, scan_run_id=requested_id or None)
    if config_ref:
        # Never promote an old config reference onto a different source.
        if not source or source != current_setup_scan_source(connection):
            raise SetupSourceScanRequired()
        requested_id = ""
    if source:
        # Config snapshots can attest a source without carrying the worker's run ID.
        # Only a completed inventory with matching saved result and consent can supply it.
        filters = {"result__result__" + key: value for key, value in contract_for(connection).items()
                   if key != "github_repo"}
        if requested_id:
            filters["run_id"] = requested_id
        else:
            filters["result__result__scan_purpose"] = "inventory"
        runs = ContentFactoryRun.objects.filter(
            organization_id=connection.organization_id, domain=connection.organization.domain,
            workflow="repo_scan", status="completed", **filters)
        for run in runs.order_by("-created_at", "-pk")[:16]:
            if (_SCAN_ID.fullmatch(run.run_id) and inventory_run_source(connection, run,
                    for_setup=True, allow_setup_scan=bool(requested_id and not connection.app_root)) == source):
                return run.run_id
    raise SetupSourceScanRequired()
