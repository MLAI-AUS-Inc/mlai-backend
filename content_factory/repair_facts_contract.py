"""Paired B5 setup extension. Facts describe one check, never an action or grant."""
import re

KEY = "repair_facts_v1"
MARKER = {"version": 1}
PUBLIC = frozenset({"public_build", "public_start", "hosting_rules", "public_data", "public_route"})
# (observed subject, stage, expected, possible input) are a single closed tuple.
# Incomplete inputs, unresolved repairs and ambiguous observations are ours.
CHECKS = {
    "build_failed": ("original", "build", "build_succeeds", "public_build"),
    "startup_failed": ("original", "startup", "start_responds", "public_start"),
    "missing_route": ("original", "routing", "route_served", "public_route"),
    "route_conflict": ("original", "routing", "route_confirmed", "hosting_rules"),
    "missing_public_input": ("original", "browser", "public_input_present", "public_data"),
    "private_boundary": ("original", "routing", "public_access", "platform"),
    "missing_platform_input": ("platform", "build", "inputs_available", "platform"),
    "unstable_render": ("original", "browser", "stable_render", "platform"),
    "render_failed": ("original", "browser", "page_rendered", "platform"),
    "candidate_failed": ("candidate", "preview", "candidate_verified", "candidate"),
    "unverified": ("platform", "discovery", "evidence_present", "platform"),
}
FIELDS = {"version", "subject", "stage", "expected", "observed", "role", "device",
          "inputs", "repair", "requires", "evidence_digest"}


def admitted(request):
    """Only a typed original setup delivery reservation can negotiate the extension."""
    if not isinstance(request, dict):
        return False
    marker = request.get(KEY)
    setup = request.get("setup_delivery_v1")
    return (marker == MARKER and type(marker["version"]) is int
            and setup == {"schema_version": 1} and type(setup["schema_version"]) is int
            and not request.get("article_delivery_v1"))


def make_facts(observed, *, evidence_digest, inputs="unknown", repair="unavailable",
               role="site", device="none"):
    """Derive input ownership from a measured result, never from a supplied action."""
    if not isinstance(observed, str) or observed not in CHECKS:
        raise ValueError("Unknown setup observation")
    subject, stage, expected, requires = CHECKS[observed]
    if (inputs not in ("complete", "incomplete", "unknown")
            or repair not in ("exhausted", "out_of_scope", "unavailable")
            or role not in ("site", "home", "listing", "article", "asset", "other")
            or device not in ("desktop", "mobile", "none")
            or not isinstance(evidence_digest, str) or not re.fullmatch("[0-9a-f]{64}", evidence_digest)
            or stage in ("build", "startup", "discovery") and (role != "site" or device != "none")
            or subject == "platform" and inputs == "complete"):
        raise ValueError("Invalid setup observation")
    if requires in PUBLIC and (inputs != "complete" or repair == "unavailable"):
        requires = "platform"
    if requires in PUBLIC and stage in ("routing", "browser") and (
            role not in ("home", "article", "listing") or device == "none"):
        raise ValueError("No public route measurement")
    return {"version": 1, "observed": observed, "subject": subject, "stage": stage, "expected": expected,
            "role": role, "device": device, "inputs": inputs, "repair": repair,
            "requires": requires, "evidence_digest": evidence_digest}


def validate_facts(value):
    """Reject additional data, inconsistent diagnoses and boolean versions."""
    if (isinstance(value, dict) and set(value) == FIELDS and type(value["version"]) is int
            and value == make_facts(value["observed"], role=value["role"], device=value["device"],
                inputs=value["inputs"], repair=value["repair"], evidence_digest=value["evidence_digest"])):
        return value
    raise ValueError("Invalid setup observation")


def validate_location(workflow, projection):
    """Only the top-level setup result can contain these closed objects."""
    result = projection["result"]

    def contains_extension(value):
        if isinstance(value, dict):
            return "adapter_outcome" in value or KEY in value or any(map(contains_extension, value.values()))
        if isinstance(value, list):
            return any(map(contains_extension, value))
        return False

    if (any(map(contains_extension, result.values()))
            or workflow != "article_system_setup" and ("adapter_outcome" in result or KEY in result)
            or KEY in result and (projection["status"] not in ("blocked", "failed")
                                  or not projection["failure"] or not projection["failure_occurrence_id"])):
        raise ValueError("Invalid setup observation location")
