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
    stopped = operation.get("state") in {"stopped", "needs_attention"}
    # Polling an earlier phase can keep touching the child after its parent
    # stopped. Only the bound parent's failure is authoritative in that case.
    terminal = status in {"failed", "blocked", "denied"}
    stopped_code = receipt.get("reason_code") if stopped else None
    blocked = terminal or bool(stopped_code)
    details = (mapping(state.get("previewFailureDetails")) or mapping(result.get("preview_failure_details"))
               or mapping(setup.get("preview_failure_details"))) if blocked else {}
    diag = mapping(details.get("diagnostics")) or details
    code = str(stopped_code or state.get("failureKind") or result.get("failure_kind")
               or setup.get("failure_kind") or receipt.get("reason_code") or "").lower() if blocked else ""
    step = str((blocked and state.get("failedStep")) or getattr(run, "current_step", "") or setup.get("current_step") or "")
    steps = getattr(run, "_prefetched_objects_cache", {}).get("steps", ())
    deferred = any(s.step_key == "seed_article_detail_proof" and (s.status == "skipped"
                   or "proof skipped" in (s.message or "").lower()) for s in steps)
    verification = mapping(setup.get("directory_build_verification")) or mapping(result.get("directory_build_verification"))
    phase = mapping(result.get("delivery_v1")).get("setup_build_phase") or verification.get("build_phase")
    created = getattr(run, "created_at", None)
    updated = (getattr(run, "last_progress_updated_at", None) or getattr(run, "job_updated_at", None)
               or getattr(run, "updated_at", None))
    progress = {
        "runId": run_id, "status": status,
        "step": step if re.fullmatch(r"[a-z0-9_]{1,96}", step) else None,
        "startedAt": created.isoformat() if created else None,
        "updatedAt": operation.get("updatedAt") if stopped and operation.get("updatedAt") else updated.isoformat() if updated else None,
        "listingPath": _public_path(state.get("routePath")) or _public_path(setup.get("route_path"))
                       or _public_path(result.get("route_path")) or _public_path(binding.get("article_surface_url")),
        "detailDeferred": deferred if steps else None,
    }
    mode = state.get("articleSurfaceMode") or binding.get("article_surface_mode") or setup.get("article_surface_mode")
    if mode:
        hint = state.get("articleSurfaceHint") or binding.get("article_surface_hint")
        progress.update(existing=mode == "existing", reused=mode == "existing" and bool(hint))
    if active_build_phase(step, phase):
        progress["buildPhase"] = phase
    if code in {"seed_detail_route_not_rendered", "adopted_seed_detail_route_not_rendered"}:
        evidence = {"error": state.get("error") or result.get("error") or setup.get("error") or getattr(run, "error", "")}
        progress.pop("buildPhase", None)
        progress = {**progress, "detailFailed": True, "detailPath": _detail_path(details, evidence),
                    "linkedPath": _public_path(diag.get("listing_detail_url_path")),
                    "step": "verify_directory_browser", "status": "blocked"}
    operation["receipt"] = {**receipt, "setup_progress": {k: v for k, v in progress.items() if v is not None}}
