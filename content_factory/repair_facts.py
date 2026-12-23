"""Read-only access to facts bound by the B5 receiver. Not authority to take action."""
from copy import deepcopy
import logging
import re

from .repair_facts_contract import KEY, PUBLIC, admitted, validate_facts
from .setup_delivery_contract import digest

logger = logging.getLogger(__name__)
BINDING = "repair_facts_binding"
PRIVATE = "adapter_progress_v1"
SETUP = "article_system_setup"


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _binding(run, metadata):
    """Tie facts to the accepted state and exact preserved failure, not just a run ID."""
    result = run.result
    return digest([run.run_id, str(run.organization_id), run.workflow, run.status, run.current_step,
                   metadata["latest"], result["failure_occurrence_id"], result["failure"],
                   result.get("adapter_outcome"), result[KEY]])


def observe(run, operation, envelope, metadata, *, authoritative):
    """Called inside the B5 commit. Never manufacture private enrollment or user intent."""
    metadata.pop(BINDING, None)
    metadata.pop(PRIVATE, None)
    if run.workflow != SETUP or run.status not in ("failed", "blocked") or not authoritative:
        return
    saved = operation.payload or {}
    source = envelope["body"]["state_projection"]["result"]
    outcome = source.get("adapter_outcome")
    private = (saved.get("private_setup_review_v2") is True
               and saved.get("adapter_pool") == "astra-private-v2")
    scope = envelope["scope"]
    if (saved.get("setup_delivery_scope") != scope or saved.get("run_id") != run.run_id
            or saved.get("attempt") != scope["operation_attempt"]):
        return
    if outcome and private:
        generation = run.result["generation"]
        metadata[PRIVATE] = {"generation": generation, "scope": digest(scope), "outcome": deepcopy(outcome),
                             "binding": digest([scope, run.run_id, generation, outcome])}
    if not admitted(saved.get("setup_delivery_request")) or not admitted(run.run_request):
        return
    facts = source.get(KEY)
    if not facts or private != bool(outcome):
        # Bounded metrics only. A missing producer remains visible as an
        # integration miss, never as a customer's missing configuration.
        stage = facts["stage"] if facts else outcome["stage"] if outcome else "none"
        logger.info("setup_observation_missing stage=%s private=%s", stage, private)
        return
    if facts == run.result.get(KEY):
        metadata[BINDING] = _binding(run, metadata)


def current_facts(run):
    """Fail closed on old, stale, conflicting, unsupported or unauthenticated facts.

    The caller must separately check current website, operation, recovery and
    membership under the existing authority locks. No worker owner is a grant.
    """
    try:
        result = run.result
        metadata = result["delivery_v1"]
        latest = metadata["latest"]
        scope = latest["scope"]
        execution = [result["generation"], result["state_version"]]
        occurrence = metadata["failure_occurrences"][result["failure_occurrence_id"]]
        facts = validate_facts(result[KEY])
        if (run.workflow != SETUP or run.status not in ("failed", "blocked")
                or not admitted(run.run_request) or metadata.get("enrolled") is not True
                or metadata.get(BINDING) != _binding(run, metadata)
                or run.domain != scope["domain"] or run.github_repo != scope["github_repo"]
                or not all(type(value) is int and value >= 0 for value in execution)
                or latest["execution"] != execution or not result["failure"]
                or occurrence["failure"] != result["failure"]
                or any(type(run.run_request.get(key)) is not type(value) or run.run_request.get(key) != value
                       for key, value in scope.items() if key not in ("domain", "github_repo"))
                or not any(item.get("processed_at") and item.get("disposition") == "applied"
                           and item.get("state_sha256") == latest["state_sha256"]
                           for item in metadata["receipts"].values())):
            return None
        if facts["requires"] in PUBLIC:
            pin = scope.get("expected_source_sha")
            outcome = result.get("adapter_outcome")
            if (not isinstance(pin, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", pin)
                    or any(item.get("source_sha") not in (None, "", pin)
                           for item in (result, _mapping(result.get(SETUP))))
                    or not outcome and (facts["requires"] != "public_build"
                                        or run.current_step != "verify_directory_build"
                                        or result["failure"]["code"] != "DIRECTORY_BUILD_BASELINE_FAILED")
                    or outcome and (outcome != _mapping(metadata.get(PRIVATE)).get("outcome")
                                    or outcome["owner"] != "team" or outcome["next_action"] != "none"
                                    or outcome["reason"] != "original_failed" or outcome["stage"] != "original")):
                return None
        return deepcopy(facts)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def retain_owned_observation(run, envelope, ticket):
    """Keep at most one historical diagnostic beside an event-owned execution.

    Called after wrapper, sender, ticket and B5 validation. This is not B5
    projection. Without the lifecycle owner's own occurrence and state join,
    a worker snapshot cannot originate a recovery, charge or transition.
    """
    from django.db import transaction
    from workflow_runs.models import ContentFactoryRun
    from .run_ownership import (REPAIR_OBSERVATION_KEY, current_execution_ticket,
                                owner_receipt, user_stop_intent)

    projection = envelope["body"]["state_projection"]
    facts = projection["result"].get(KEY)
    if (not facts or envelope["workflow"] != SETUP or run.workflow != SETUP
            or not admitted(run.run_request) or envelope["run_id"] != run.run_id):
        return
    scope = envelope["scope"]
    # Empty root is omitted on the B5 wire. Connection target and source
    # run ID exist only on the validated ticket, never on the B5 scope.
    if (scope.get("client_request_id") != owner_receipt(run)["identity"]["dispatch_key"]
            or not scope.get("expected_source_sha")
            or any(type(scope.get(field)) is not type(value) or scope.get(field) != value
                   for field, value in ticket["scope"].items() if field not in ("source_run_id", "connection_target_id"))
            or any(scope.get(field, "") != (run.run_request.get(field) or "") for field in ("branch", "app_root"))):
        return
    with transaction.atomic():
        current = ContentFactoryRun.objects.select_for_update().filter(pk=run.pk, run_id=run.run_id,
            organization_id=run.organization_id, workflow=SETUP).first()
        if (not current or not admitted(current.run_request) or user_stop_intent(current)
                or current_execution_ticket(current) != ticket
                or current.approval_state != "not_required" or current.status in ("cancelled", "denied", "completed")):
            return
        identity = digest(ticket)
        version = envelope["execution"]["state_version"]
        previous = _mapping(current.result.get(REPAIR_OBSERVATION_KEY))
        if previous.get("ticket") == identity and previous.get("state_version", -1) >= version:
            return
        observation = {"version": 1, "ticket": identity, "scope": digest(scope),
                       "state_version": version, "state_sha256": envelope["state_sha256"],
                       "occurrence": projection["failure_occurrence_id"], "facts": deepcopy(facts)}
        # Do not fire workflow signals or advance the reconciliation clock.
        ContentFactoryRun.objects.filter(pk=current.pk).update(
            result={**current.result, REPAIR_OBSERVATION_KEY: observation})
