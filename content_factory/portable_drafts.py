"""Pure portable-draft intent and snapshot validation, without repository authority."""

import re
from types import SimpleNamespace

from .website_contract import CONNECTION_FIELDS, WebsiteAuthorityError, connection_contract

REPOSITORY_CONFIG_FIELDS = frozenset({
    "article_template", "design_guide", "resource_prompt", "scan_summary", "tech_stack",
    "installed_packages", "repo_execution_contract", "build_healing_hints", "article_system",
    "article_system_setup_cache", "scan_artifact_cache", "framework_component_specs",
    "last_scanned_sha", "last_scanned_at", "scan_request_fingerprint", "publish_targets",
    "default_publish_target_id", "generated_components", "component_mapping", "design_snapshot",
    "visual_context", "renderer_style_profile", "reference_screenshots", "directory_style_feedback",
    "articles_scaffolded", "articles_scaffold_pr_url", "articles_scaffold_preview_url",
    "article_path_pattern", "registry_path", "repository_inventory",
})

PORTABLE_CALLBACK_EVENTS = frozenset({
    "content_ready", "generation_failed", "generation_blocked", "article_progress",
    "article_admission_attention", "error",
})
PORTABLE_WORKFLOWS = frozenset({"article_generation", "direct_generate", "confirmed_topic", "article_revision", "component_revision"})
PORTABLE_RUN_CONTROLS = frozenset({"resume", "cancel", "deny", "revise", "regenerate-image", "regenerate-images", "preview"})

PORTABLE_DISPATCH_RESERVATION = "portable_dispatch_intent_reserved"


def portable_dispatch_snapshot_allowed(run, remote_run_id, payload):
    """Bind a first snapshot only to a backend-reserved draft intent, also to one that was stopped since."""
    saved = getattr(run, "run_request", None)
    incoming = payload.get("run_request") if isinstance(payload, dict) else None
    if not isinstance(saved, dict) or not isinstance(incoming, dict):
        return False
    key = str(saved.get("client_request_id") or "").strip()
    if (not key or key != str(getattr(run, "run_id", ""))
            or not saved.get(PORTABLE_DISPATCH_RESERVATION)
            or getattr(run, "status", "") not in {"queued", "blocked", "cancelled"}
            or not saved.get("dispatch_pending_resolution")
            or incoming.get("client_request_id") != key
            or (payload.get("client_request_id") and payload["client_request_id"] != key)
            or not remote_run_id or remote_run_id == key):
        return False
    for field in ("topic", "source_run_id", "author_id"):
        if field in incoming and incoming[field] != saved.get(field):
            return False
    # The worker shortens a title that was ordered as its own search words before its first report ("Registering a
    # company: a guide for first-time founders" becomes "registering a company"). It then still names the title.
    if ("target_keyword" in incoming and incoming["target_keyword"] != saved.get("target_keyword")
            and (not saved.get("topic") or incoming.get("requested_editorial_title") != saved["topic"])):
        return False
    from .editorial_run_state import EditorialRunConflict, merge_editorial_run_snapshot
    try:
        merge_editorial_run_snapshot(
            {"workflow": run.workflow, "domain": run.domain, "run_request": saved},
            {**payload, "workflow": payload.get("workflow") or run.workflow,
             "domain": payload.get("domain") or run.domain},
        )
    except EditorialRunConflict:
        return False
    target = SimpleNamespace(run_id=remote_run_id, domain=run.domain, workflow=run.workflow,
                             github_repo=run.github_repo, run_request=saved)
    return portable_run_update_allowed(target, payload, event_type=str(payload.get("event_type") or payload.get("event") or ""))


def portable_run_control_allowed(run, action, payload):
    """Permit editorial controls from original intent without website authority."""
    return action in PORTABLE_RUN_CONTROLS and portable_run_update_allowed(run, payload)


def portable_run_update_allowed(run, payload, *, event_type=""):
    """Allow draft-only updates from original durable intent, never sender claims.

    This grants no repository configuration, preview, publication or token access.
    Only editorial controls, callbacks and run snapshots opt in to this exception.
    """
    if not original_portable_run(run):
        return False
    if getattr(run, "workflow", "") not in PORTABLE_WORKFLOWS or (event_type and event_type not in PORTABLE_CALLBACK_EVENTS):
        return False
    if payload.get("domain") and str(payload["domain"]).lower().strip() != str(run.domain).lower().strip():
        return False
    workflow_groups = ({"article_generation", "direct_generate", "confirmed_topic"}, {"article_revision", "component_revision"})
    allowed_workflows = next((group for group in workflow_groups if run.workflow in group), {run.workflow})
    if payload.get("workflow") and payload["workflow"] not in allowed_workflows:
        return False
    if any(payload.get(key) and str(payload[key]) != str(run.run_id) for key in ("run_id", "job_id")):
        return False
    editorial_status_paths = set()
    editorial_repository_paths = set()
    request = payload.get("run_request")
    if isinstance(request, dict) and request.get("editorial_admission") is not None:
        from .editorial_run_state import EditorialRunConflict, merge_editorial_run_snapshot
        try:
            # Catalog approvals are immutable editorial observations, not a
            # publication lease. Validate their schema, selection hash, brief,
            # tenant and any saved admission before distinguishing these paths.
            merge_editorial_run_snapshot(
                {"workflow": run.workflow, "domain": run.domain, "run_request": run.run_request},
                {**payload, "workflow": payload.get("workflow") or run.workflow,
                 "domain": payload.get("domain") or run.domain},
            )
        except EditorialRunConflict:
            return False
        editorial_status_paths = {
            ("run_request", "editorial_admission", kind, "status")
            for kind in ("audience", "offer")
        }
        # An unchanged admission is historical editorial evidence. Its former
        # repository cannot grant any capability to this portable draft.
        editorial_repository_paths = {("run_request", "editorial_admission", "github_repo")}
    forbidden = REPOSITORY_CONFIG_FIELDS | set(CONNECTION_FIELDS) | {
        "github_token", "github_installation_id", "expected_source_sha", "source_sha", "repo_head_sha", "commit_sha",
        "branch", "branch_name", "head_sha", "pr_url", "pr_number", "pull_request_url", "publish_url",
        "live_preview", "live_preview_url", "preview_url", "preview_commit_sha", "verified_sha", "capabilities",
        "publishingReady", "previewSupported", "build_verified", "route_is_live", "preview_content_verified",
        "website_connection", "article_system_setup", "publish_child_run_id", "setup_run_id",
        "connection_id", "connectionId", "connectionGeneration", "connectionTargetId", "repositoryId",
        "websiteConnectionId", "websiteConnection", "livePreview", "previewUrl", "livePreviewUrl", "prUrl",
    }
    def safe(value, path=()):
        if isinstance(value, dict):
            for key, item in value.items():
                normalized_key = re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).lower()
                if (key in forbidden or normalized_key in forbidden) and item not in (None, "", False, [], {}):
                    return False
                if normalized_key in {"delivery_mode", "requested_delivery_mode", "resolved_delivery_mode", "publish_resolution"} and item not in (None, "", "content_only"):
                    return False
                if (normalized_key == "github_repo" and item and item != getattr(run, "github_repo", "")
                        and path + (key,) not in editorial_repository_paths):
                    return False
                if normalized_key == "domain" and item and str(item).lower().strip() != str(run.domain).lower().strip():
                    return False
                editorial_approval = item == "approved" and path + (key,) in editorial_status_paths
                if normalized_key in {"status", "publish_status", "publish_stage", "merge_status", "approval_state"} and item in ("published", "merged", "approved", "auto_approved", "pr_created", "draft_pr_created", "setup_pr_created") and not editorial_approval:
                    return False
                if not safe(item, path + (key,)):
                    return False
        elif isinstance(value, list):
            return all(safe(item, path + (index,)) for index, item in enumerate(value))
        return True
    return safe(payload)



# How a run keeps that its founder chose a draft without a website. A change to such a draft keeps it too: the worker makes
# it from its saved source, and its reports are let in by what our own row says, never by what they claim.
PORTABLE_CONSENT = {"delivery_mode": "content_only", "delivery_mode_confirmed": True, "delivery_mode_explicit": True}


def explicit_portable_request(payload):
    """Require an explicit confirmed draft choice; saved defaults are not consent."""
    mode = payload.get("delivery_mode", payload.get("deliveryMode"))
    confirmed = payload.get("delivery_mode_confirmed", payload.get("deliveryModeConfirmed", payload.get("delivery_mode_explicit", payload.get("deliveryModeExplicit"))))
    return (mode == "content_only" and (confirmed is True or str(confirmed).lower() in {"true", "1"})
            and payload.get("resolved_delivery_mode", payload.get("resolvedDeliveryMode")) in (None, "", "content_only"))


def original_portable_run(run):
    """Only original persisted unbound draft intent can bypass repository work."""
    original = getattr(run, "run_request", None)
    try:
        return (isinstance(original, dict) and explicit_portable_request(original)
                and not connection_contract(original)
                and original.get("resolved_delivery_mode") in (None, "", "content_only"))
    except WebsiteAuthorityError:
        # Malformed stored authority is never permission to bypass its fence.
        return False


# Owner decision (17 Oct 2026): "Article delivery should always be website
# preview so I can always view the article." A company with a connected website
# never stores, reports or starts a ``content_only`` (portable) article. Paused
# publishing still previews; a disconnected or revoked website has nothing to
# preview on, so portable drafts remain its only (and permitted) delivery.
WEBSITE_PREVIEW_CONNECTION_STATES = frozenset({"connected", "paused"})
_REQUEST_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def has_connected_website(config):
    """True when the company's selected website can host an article preview.

    A company whose articles MLAI hosts publishes repo-free drafts instead, even
    while its repository connection stays in place.
    """
    if config is None or not getattr(config, "website_connection_id", None):
        return False
    connection = getattr(config, "website_connection", None)
    return getattr(connection, "state", None) in WEBSITE_PREVIEW_CONNECTION_STATES


def website_preview_delivery_mode(config, mode):
    """Return the storable delivery mode: ``content_only`` becomes ``review_draft``
    for a company with a connected website; every other value is unchanged."""
    if str(mode or "").strip() == "content_only" and has_connected_website(config):
        return "review_draft"
    return mode


def requests_content_only(payload):
    """True for an explicit or confirmed ``content_only`` article start request.

    Mirrors the start path's first-present alias reads, so no spelling of the
    flags (older desktops send ``deliveryModeExplicit``) slips past the rule.
    """
    payload = payload if isinstance(payload, dict) else dict(payload or {})

    def first(*keys):
        for key in keys:
            if key in payload:
                return payload.get(key)
        return None

    def flag(value):
        return value.strip().lower() in _REQUEST_TRUE_VALUES if isinstance(value, str) else bool(value)

    if str(first("delivery_mode", "deliveryMode") or "").strip() != "content_only":
        return False
    return (flag(first("delivery_mode_explicit", "deliveryModeExplicit"))
            or flag(first("delivery_mode_confirmed", "deliveryModeConfirmed")))


# P1.8 (IF-P1-10): any article started before the website verifies is
# copy-ready, and a verified website upgrades an article to a repository
# review draft only once the owner chose "Publish automatically".
COPY_READY_FLAG = "ARTICLES_COPY_READY_BEFORE_VERIFICATION_ENABLED"


def portable_starts_for_all():
    """Allow private, explicitly selected drafts independently of website setup."""
    from django.conf import settings
    return bool(getattr(settings, "ARTICLES_PORTABLE_START_ALL_COHORTS_ENABLED", False))


def copy_ready_before_verification(organization, config=None):
    """True when ``ARTICLES_COPY_READY_BEFORE_VERIFICATION_ENABLED`` and the founder journey are on."""
    from django.conf import settings
    if organization is None or not getattr(settings, COPY_READY_FLAG, False):
        return False
    from .founder_journey_cohort import is_new_journey
    return is_new_journey(organization, config)


def publishes_automatically(organization, config=None):
    """True when the marker records the owner's "Publish automatically" choice."""
    from .founder_journey_cohort import read_marker
    marker = read_marker(organization, config) or {}
    return isinstance(marker.get("publishAutomatically"), dict)


def keeps_copy_ready_start(organization, config, payload, *, can_generate_article):
    """True when an explicit content_only start for a connected website stays copy-ready.

    ``can_generate_article`` is a zero-argument callable returning today's
    ``canGenerateArticle``; it is called only when the owner chose "Publish
    automatically", the one case where a ready website still upgrades the
    article to a review draft. False (today's preview rule) for every
    organisation outside the gate and for any request that is not an explicit,
    confirmed portable choice.

    When this is True the caller must continue with :func:`copy_ready_request`,
    so the start leaves as a portable run however the client spelled its
    confirmation. A start that names no delivery mode is outside this gate and
    keeps today's repository path: enforcing "Publish automatically" beyond the
    content_only upgrade is P2.13.
    """
    if portable_starts_for_all() and requests_content_only(payload):
        return True
    if not copy_ready_before_verification(organization, config) or not explicit_portable_request(payload):
        return False
    if not publishes_automatically(organization, config):
        return True
    return not can_generate_article()


def copy_ready_request(data):
    """A copy of a start request that every later read sees as an explicit content_only choice.

    :func:`explicit_portable_request` accepts ``deliveryModeConfirmed`` alone,
    while the rest of the article start reads only the explicit marker. The
    snake_case keys are read first by every alias lookup, so this copy makes
    the start a portable run with no repository or connection ids.
    """
    items = data.items() if hasattr(data, "items") else ()
    return {**dict(items), "delivery_mode": "content_only", "delivery_mode_explicit": True,
            "delivery_mode_confirmed": True}


def copy_ready_reported_mode(config):
    """``"content_only"`` while a new-journey website would not upgrade articles, else None.

    That is the case until the website has a verified connection and the owner
    chose "Publish automatically". None (today's report) outside the gate.
    """
    from django.conf import settings
    if config is None or not getattr(settings, COPY_READY_FLAG, False):
        return None
    organization = getattr(config, "organization", None)
    if not copy_ready_before_verification(organization, config):
        return None
    from .founder_journey_cohort import has_connected_website as has_verified_website
    if has_verified_website(organization) and publishes_automatically(organization, config):
        return None
    return "content_only"
