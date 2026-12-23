"""Closed data shared by the article setup sender and receiver. No text, URLs or grants."""
from __future__ import annotations

import re

REASONS = (
    "discovery_required", "github_access_required", "cms_access_required", "article_review_required",
    "draft_only", "missing_assets", "missing_dependencies", "service_unavailable", "original_failed",
    "verification_failed", "capacity_exhausted", "delivery_pending", "unsupported", "checking",
    "cancelled", "superseded",
)
STAGES = ("none", "discovery", "preparation", "original", "editing", "verification", "review", "delivery", "article")
ACTIONS = ("choose_articles_page", "authorize_github", "connect_cms", "review", "none")
RESUME = ("selection", "access", "provisioning", "review", "delivery", "automatic", "none")
OWNERS = ("founder", "team", "system")
REFERENCE = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
ROUTE = r"^/(?:[\w~-]+(?:\.[\w~-]+)*/)*[\w~-]+(?:\.[\w~-]+)*/?$"
FIELDS = {"version", "reason", "secondary_reasons", "stage", "owner", "next_action",
          "checkpoint", "resume_when", "progress", "draft_ref", "choices"}
_POLICY = {
    "github_access_required": ("founder", "authorize_github", "access"),
    "cms_access_required": ("founder", "connect_cms", "access"),
    "delivery_pending": ("system", "none", "delivery"),
    "checking": ("system", "none", "automatic"),
    "cancelled": ("system", "none", "none"),
    "superseded": ("system", "none", "none"),
}


def allowed_path(value):
    """Relative public listing path, never an authority, command or credential."""
    return (isinstance(value, str) and len(value) <= 160 and re.fullmatch(ROUTE, value)
            and not re.search(r"(?i)(?:^|/)(?:admin|internal|private|auth|api|token|secret|login|logout|oauth)(?:/|$)", value))


def make_outcome(reason, *, stage, checkpoint, progress, secondary_reasons=(), draft_ref=None,
                 choices=(), reviewable=False):
    """Prioritize missing authority, preserve other known causes, and derive the one allowed intent."""
    reasons = list(dict.fromkeys([reason, *secondary_reasons]))
    if reason not in ("checking", "cancelled", "superseded", "delivery_pending"):
        reason = next((key for key in ("github_access_required", "cms_access_required") if key in reasons), reason)
    reasons.remove(reason)
    if (reason not in REASONS or stage not in STAGES or checkpoint not in STAGES
            or type(progress) is not int or not 0 <= progress <= 100
            or any(key not in REASONS or key in ("checking", "cancelled", "superseded", "delivery_pending")
                   for key in reasons)
            or draft_ref is not None and (not isinstance(draft_ref, str) or not re.fullmatch(REFERENCE, draft_ref))):
        raise ValueError("Invalid adapter outcome")
    paths = list(choices)
    if len(paths) > 8 or any(not allowed_path(path) for path in paths) or len(set(paths)) != len(paths):
        raise ValueError("Invalid listing choices")
    owner, action, resume = _POLICY.get(reason, ("team", "none", "provisioning"))
    if reason == "discovery_required" and len(paths) >= 2:
        owner, action, resume = "founder", "choose_articles_page", "selection"
    if reason == "article_review_required" and reviewable is True:
        owner, action, resume = "founder", "review", "review"
    return {"version": 1, "reason": reason, "secondary_reasons": reasons, "stage": stage, "owner": owner,
            "next_action": action, "checkpoint": checkpoint, "resume_when": resume, "progress": progress,
            "draft_ref": draft_ref, "choices": paths}


def validate_outcome(value):
    """Reject unknown fields and contradictory intent, never expose raw inputs in diagnostics."""
    try:
        if (isinstance(value, dict) and set(value) == FIELDS and type(value["version"]) is int
                and isinstance(value["choices"], list) and isinstance(value["secondary_reasons"], list)
                and value == make_outcome(value["reason"], stage=value["stage"], checkpoint=value["checkpoint"],
                    progress=value["progress"], secondary_reasons=value["secondary_reasons"],
                    draft_ref=value["draft_ref"], choices=value["choices"], reviewable=value["next_action"] == "review")):
            return value
    except (TypeError, ValueError):
        pass
    raise ValueError("Invalid adapter outcome")
