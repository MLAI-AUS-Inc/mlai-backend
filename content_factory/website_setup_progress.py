"""Project the current setup attempt for the owner without exposing provider logs."""
import re
from urllib.parse import urlsplit

from .activation import mapping


def active_build_phase(step, phase):
    """A completed build cannot describe a later step in the same run."""
    return phase if (step, phase) in (
        ("verify_directory_build", "candidate"),
        ("prepare_branch", "adopted_source"),
        ("prove_directory_publish_surface", "branch_repair"),
    ) else None


def _public_path(value):
    if not isinstance(value, str) or len(value) > 1024:
        return None
    # Only local paths. Never echo provider hosts, credentials or query values.
    if not re.fullmatch(r"/[\w./~-]*", value) or "//" in value or set(value.split("/")) & {".", ".."}:
        return None
    return value


def _detail_path(details, state):
    """Read the worker's path, with a bounded fallback for pre-upgrade failures."""
    diagnostics = mapping(details.get("diagnostics")) or details
    path = _public_path(mapping(diagnostics.get("seed_detail_verification")).get("detail_url_path"))
    if path:
        return path
    try:
        url = urlsplit(str(diagnostics.get("tested_seed_detail_url") or ""))
        listing = urlsplit(str(details.get("tested_preview_url") or ""))
        if url.scheme == "https" and url.netloc == listing.netloc and url.netloc:
            return _public_path(url.path)
    except ValueError:
        pass
    match = re.search(r"at its detail URL \((/[^)]{1,1023})\)", str(state.get("error") or "")[:4096])
    return _public_path(match[1]) if match else None


def attach_setup_progress(journey, state, runs):
    """Join only a current, company-scoped setup child already loaded for this view."""
    journey, state = mapping(journey), mapping(state)
    operation = mapping(journey.get("operation"))
    receipt = mapping(operation.get("receipt"))
    run_id = receipt.get("setup_run_id") or receipt.get("child_run_id")
    if (operation.get("action") != "prepare" or not run_id or operation.get("state") in {"cancelled", "completed"}
            or not journey.get("connectionId") or journey.get("connectionGeneration") is None
            or not mapping(journey.get("repository")).get("id") or journey.get("deletionEpoch") is None
            or receipt.get("child_run_id") not in (None, "", run_id)):
        return
    run = next((r for r in runs or () if getattr(r, "run_id", None) == run_id
                and getattr(r, "workflow", None) == "article_system_setup"), None)
    binding = mapping(getattr(run, "run_request", None))
    if (binding.get("website_connection_id") != journey["connectionId"]
            or binding.get("connection_generation") != journey["connectionGeneration"]
            or binding.get("deletion_epoch") != journey.get("deletionEpoch")
            or str(binding.get("repository_id")) != str(mapping(journey.get("repository")).get("id"))):
        return
    if (state.get("setupRunId") != run_id or state.get("connectionId") != journey["connectionId"]
            or state.get("connectionGeneration") != journey["connectionGeneration"]):
        state = {}
    result = mapping(getattr(run, "result", None))
    setup = mapping(result.get("article_system_setup"))
    status = run.status
    blocked = status in {"failed", "blocked", "denied"}
    details = mapping(state.get("previewFailureDetails")) if blocked else {}
    diag = mapping(details.get("diagnostics")) or details
    code = str(state.get("failureKind") or receipt.get("reason_code") or "").lower() if blocked else ""
    step = str((blocked and state.get("failedStep")) or getattr(run, "current_step", "") or setup.get("current_step") or "")
    steps = getattr(run, "_prefetched_objects_cache", {}).get("steps", ())
    deferred = any(s.step_key == "seed_article_detail_proof" and (s.status == "skipped"
                   or "proof skipped" in (s.message or "").lower()) for s in steps)
    verification = mapping(setup.get("directory_build_verification")) or mapping(result.get("directory_build_verification"))
    phase = mapping(result.get("delivery_v1")).get("setup_build_phase") or verification.get("build_phase")
    created = getattr(run, "created_at", None)
    updated = getattr(run, "updated_at", None)
    progress = {
        "runId": run_id, "status": status,
        "step": step if re.fullmatch(r"[a-z0-9_]{1,96}", step) else None,
        "startedAt": created.isoformat() if created else None,
        "updatedAt": updated.isoformat() if updated else None,
        "listingPath": _public_path(state.get("routePath")) or _public_path(setup.get("route_path")),
        "detailDeferred": deferred if steps else None,
    }
    if state.get("articleSurfaceMode"):
        existing = state["articleSurfaceMode"] == "existing"
        progress.update(existing=existing, reused=existing and bool(state.get("articleSurfaceHint")))
    if active_build_phase(step, phase):
        progress["buildPhase"] = phase
    if code in {"seed_detail_route_not_rendered", "adopted_seed_detail_route_not_rendered"}:
        progress.update(detailFailed=True, detailPath=_detail_path(details, state), linkedPath=_public_path(diag.get("listing_detail_url_path")))
    operation["receipt"] = {**receipt, "setup_progress": {k: v for k, v in progress.items() if v is not None}}
