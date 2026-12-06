"""Replace one stale, unapproved staff-recovered preview at the owner's request."""

from founder_tools.services import user_may_use_organization
from workflow_runs.models import ContentFactoryRun

from .activation import mapping
from .models import OrganizationContentConfig
from .staff_setup_recovery import CLAIM
from .website_connections import authority_guard, observed_source_sha
from .website_contract import SHA_PATTERN, WebsiteAuthorityError


def offer(op, site, *, lock=False):
    """A saved and otherwise verified review can be replaced when its base moves."""
    if op is None or op.action != "prepare" or op.state not in {"needs_user", "running"}:
        return None
    from . import website_model_led_setup, website_prepare_setup_cap, website_setup_preview
    from .website_prepare import SETUP_PR_RESULT_KEYS
    from .website_run_authority import event_owned

    receipt = mapping(op.receipt)
    claim = mapping(receipt.get(CLAIM))
    run_id = receipt.get("child_run_id")
    attempt = mapping(op.payload).get("attempt", 1)
    owner_action = mapping(receipt.get("user_action"))
    if (site.state != "connected" or op.generation != site.generation or op.connection_id != site.pk
            or claim.get("state") != "review" or not run_id or claim.get("run_id") != run_id
            or receipt.get("setup_run_id") != run_id or owner_action.get("id") != "review_setup"
            or owner_action.get("run_id") != run_id or receipt.get("hosted_verification_run_id")
            or type(attempt) is not int or attempt < 1 or receipt.get("goal") or receipt.get(website_prepare_setup_cap.HELD_KEY)):
        return None
    rows = ContentFactoryRun.objects.filter(organization_id=site.organization_id, run_id=run_id,
        workflow="article_system_setup")
    run = (rows.select_for_update() if lock else rows).first()
    if (run is None or event_owned(run) or not website_setup_preview.recoverable(run)
            or mapping(run.run_request).get("operation_id") != claim.get("workflow_operation")
            or not claim.get("workflow_operation")):
        return None
    result = mapping(run.result)
    setup = mapping(result.get("article_system_setup"))
    if (any(value.get(key) for value in (result, setup) for key in SETUP_PR_RESULT_KEYS)
            or site.repository_mutations.filter(run_id=run_id).exclude(pr_url="").exists()):
        return None
    preview, captured_site = website_setup_preview.visual_for(run, site.organization)
    source = observed_source_sha(site)
    if (not captured_site or captured_site.pk != site.pk or preview.get("kind") != "exact"
            or not SHA_PATTERN.fullmatch(source) or preview["source_sha"] == source
            or website_model_led_setup.reviewed_base(run, preview["candidate_sha"], site, review_pending=True)
                != preview["source_sha"]):
        return None
    article_system = OrganizationContentConfig.objects.filter(website_connection=site,
        organization_id=site.organization_id).values_list("article_system", flat=True).first()
    selected = mapping(mapping(article_system).get("pending_article_system_setup"))
    if (selected.get("setup_run_id") or selected.get("setupRunId")) != run_id:
        return None
    return {"operation_id": str(op.pk), "operation_attempt": attempt, "run_id": run_id,
            "preview_revision": preview["revision"], "source_sha": source}


def _changed():
    return WebsiteAuthorityError("website_operation_changed", "The saved setup review changed. Reload Articles setup.")


def refresh(config, *, company_id, user, expected, submitted):
    """Verify current GitHub source and reserve one new scan using the saved setup."""
    from .website_journey import current_operation
    from .website_prepare import _cancel_prepare_child, _source_recheck_values
    from .website_prepare_setup_cap import dispatched

    if (not isinstance(submitted, dict) or set(submitted) != {
            "operation_id", "operation_attempt", "run_id", "preview_revision", "source_sha"}
            or type(submitted["operation_attempt"]) is not int
            or not isinstance(submitted["source_sha"], str) or not SHA_PATTERN.fullmatch(submitted["source_sha"])):
        raise _changed()
    site = config.website_connection
    if site is None:
        raise _changed()

    def owner_operation(current, *, lock=False):
        if (not user.is_active or current.authorized_by_id != user.pk
                or not user_may_use_organization(user, current.organization)):
            raise WebsiteAuthorityError("website_owner_review_required", "Only the founder who connected this website can refresh its setup.", status=403)
        op = current_operation(current)
        if op is None or str(op.pk) != submitted["operation_id"]:
            raise _changed()
        if lock:
            op = current.operations.select_for_update().get(pk=op.pk)
        if (str(mapping(op.payload).get("company_id")) != str(company_id)
                or str(mapping(op.payload).get("requested_by_user_id")) != str(user.pk)):
            raise _changed()
        return op

    binding = {**expected, "domain": site.organization.domain, "github_repo": site.github_repo}
    with authority_guard(binding, action="read") as current:
        op = owner_operation(current)
        if mapping(mapping(op.receipt).get(CLAIM)).get("replacement_offer") == submitted:
            return op
        if offer(op, current) != submitted:
            raise _changed()

    # The native setup authority preflight contacts GitHub before locking. The
    # same owner, preview revision, receipt and observed source are rechecked.
    with authority_guard({**binding, "expected_source_sha": submitted["source_sha"]},
                         action="setup", require_current_head=True, nested_review_dispatch=True) as current:
        op = owner_operation(current, lock=True)
        claim = mapping(mapping(op.receipt).get(CLAIM))
        if claim.get("replacement_offer") == submitted:
            return op
        if offer(op, current, lock=True) != submitted:
            raise _changed()
        _cancel_prepare_child(op, config)
        values = _source_recheck_values(op, message="Checking the latest website changes for a fresh setup preview.")
        values["payload"].update(repair_setup=True, user_clicks=op.payload.get("user_clicks", 1) + 1)
        values["receipt"].update(reason_code="", failure_class="", retryable=False, dispatch_outcome="new_attempt",
            **{CLAIM: {**claim, "state": "superseded", "replacement_offer": submitted,
                       "dispatches_before_replacement": len(dispatched(op))}})
        for key, value in values.items():
            setattr(op, key, value)
        op.save(update_fields=[*values, "updated_at"])
        return op


def replacement_dispatch_allowed(op, source_sha):
    """One replacement on the accepted source, without clearing the existing dispatch cap."""
    from .website_prepare_setup_cap import dispatched

    claim = mapping(mapping(op.receipt).get(CLAIM))
    accepted = mapping(claim.get("replacement_offer"))
    attempt = accepted.get("operation_attempt")
    return bool(claim.get("state") == "superseded" and type(attempt) is int
        and mapping(op.payload).get("attempt") == attempt + 1
        and source_sha and source_sha == accepted.get("source_sha")
        and claim.get("dispatches_before_replacement") == len(dispatched(op)))
