"""Owner recovery for a stopped articles setup, without disconnecting the site."""

from django.utils import timezone

from founder_tools.services import user_may_use_organization
from workflow_runs.models import ContentFactoryRun

from . import website_goal as goals
from . import website_goal_budget, website_setup_consent, website_setup_preview
from .article_setup_reset import article_setup_reset_excluded_run_ids
from .models import OrganizationContentConfig
from .stopped_replay import reopen_guard
from .website_connections import (
    _current_run_scope_filter, authority_guard, observed_source_sha, open_setup_pr_run,
)
from .website_contract import WebsiteAuthorityError, connection_contract
from .website_goal import mapping
from .website_rollout import repository_write_policy

SCAN_AND_SETUP = ("repo_scan", "content_factory_scan", "article_system_setup")
WATCHED_WORKFLOWS = (*SCAN_AND_SETUP, "native_verification", "hosted_native_verification")


def restarting(op):
    """Match the restarted attempt across redeliveries, ending at the next attempt."""
    payload = mapping(getattr(op, "payload", None))
    attempt = mapping(payload.get("last_setup_restart")).get("operation_attempt")
    return type(attempt) is int and payload.get("attempt") == attempt + 1


def _owner(op, site, company_id, user):
    return (op is not None and op.action == "prepare" and op.connection_id == site.pk
            and op.generation == site.generation and site.state == "connected"
            and user is not None and user.is_active and site.authorized_by_id == user.pk
            and str(op.payload.get("company_id")) == str(company_id)
            and str(op.payload.get("requested_by_user_id")) == str(user.pk)
            and user_may_use_organization(user, site.organization))


def _can_recheck_goal(op, now):
    """Retain the original ready goal, its choices, deadline and spend."""
    if "goal" not in op.receipt:
        return not website_setup_consent.enabled(op.connection.organization_id)
    goal = mapping(op.receipt["goal"])
    if (goal.get("target") != "ready" or not goals.enrolled(op.connection.organization_id)
            or not goals.valid_goal(goal, goals.scope_for(op.connection, op.payload["company_id"]))):
        return False
    if goal.get("consent") is not None or website_setup_consent.enabled(op.connection.organization_id):
        if (not website_setup_consent.valid(goal)
                or goal["consent"]["owner_user_id"] != str(op.connection.authorized_by_id)):
            return False
    return not (website_goal_budget.enabled() and website_goal_budget.exhaustion(goal, now=now, action="scan"))


def _held(op, now):
    from .staff_setup_recovery import retains_child
    from .staff_verified_setup_recovery import holds
    from .website_prepare_counters import owner_can_retry
    from .website_prepare_sticky_stop import scan_budget_reached
    from .website_setup_doctor_repairs import automatic_retry_overdue, queued_for

    receipt = op.receipt
    return (not owner_can_retry(op.state, receipt)
            or receipt.get("hold_owner") or receipt.get("remote_outcome_unknown")
            or receipt.get("first_article_billing") or receipt.get("first_article_billing_wait")
            or receipt.get("merged_setup_run_id") or receipt.get("hosted_verification_run_id")
            or mapping(receipt.get("user_action")).get("id") not in (None, "", "retry", "open_run", "choose_article_channel")
            or retains_child(op) or holds(op) or (queued_for(op, receipt) and not automatic_retry_overdue(op, now))
            or not _can_recheck_goal(op, now) or reopen_guard(op, now=now)
            or scan_budget_reached(op, now=now))


def _recovery(op, config, *, lock=False):
    """Prefer the selected exact review. Only settled failures can start over."""
    from .founder_journey import is_retrying
    from .website_run_authority import event_owned
    from .website_prepare import SETTLED_CHILD_STATUSES, SETUP_PR_RESULT_KEYS
    from .website_repository_identity import has_pausing_blocker

    site = op.connection
    runs = ContentFactoryRun.objects.filter(_current_run_scope_filter(site),
        organization_id=site.organization_id, workflow__in=SCAN_AND_SETUP)
    if lock:
        runs = runs.select_for_update()
    setup = runs.filter(workflow="article_system_setup").order_by("-created_at", "-pk").first()
    pending = mapping(mapping(config.article_system).get("pending_article_system_setup"))
    selected = pending.get("setup_run_id") or pending.get("setupRunId")
    if selected and (not setup or selected != setup.run_id):
        return {}
    if not selected and pending.get("status") == "pending_generation":
        return {}
    if setup and website_setup_preview.recoverable(setup):
        preview = website_setup_preview.founder_preview(setup, site.organization)
        if selected and preview and preview.get("approval_eligible"):
            return {"review_setup_run_id": setup.run_id}
        return {}
    # A newer review may replace the old error above. Starting a new run
    # requires the failure to still be the one this preparation stopped on.
    failed_id = op.receipt.get("setup_run_id")
    if failed_id and (not setup or setup.run_id != failed_id):
        return {}
    if setup:
        result = mapping(setup.result)
        if (setup.status not in {"failed", "blocked", "denied", "cancelled"}
                or event_owned(setup) or is_retrying(setup)
                or mapping(getattr(setup, "run_request", None)).get("dispatch_pending_resolution")
                or setup.approval_state == "approved" or setup.pr_url
                or any(data.get(key) for data in (result, mapping(result.get("article_system_setup")))
                       for key in SETUP_PR_RESULT_KEYS)
                or site.repository_mutations.filter(run_id=setup.run_id).exclude(pr_url="").exists()):
            return {}
    if (has_pausing_blocker(site) or mapping(site.capabilities).get("publishingReady")
            or not repository_write_policy(site.organization.domain)["allowed"]
            or _held(op, timezone.now())):
        return {}
    # A missing dispatch acknowledgement can mean a worker is still writing.
    # Do not cancel that work or open a second proposal alongside it.
    if (site.operations.filter(generation=site.generation, action="workflow",
            payload__workflow__in=WATCHED_WORKFLOWS,
            state__in=("running", "pending")).exists()
            or runs.exclude(status__in=SETTLED_CHILD_STATUSES).exists()
            or open_setup_pr_run(site, source_sha=observed_source_sha(site) or site.verified_sha)):
        return {}
    attempt = op.payload.get("attempt", 1)
    if type(attempt) is not int or attempt < 1:
        return {}
    restart = {"operation_id": str(op.pk), "operation_attempt": attempt}
    if setup:
        restart["setup_run_id"] = setup.run_id
    return {"restart_setup": restart}


def offer(op, config, *, company_id, user):
    """Add the available recovery action only to the connecting owner's read."""
    if (op is None or op.state not in {"stopped", "needs_attention"}
            or not _owner(op, config.website_connection, company_id, user)):
        return {}
    return _recovery(op, config)


def _changed():
    return WebsiteAuthorityError("website_operation_changed",
        "Your website setup has changed. Refresh Articles to see the latest step.")


def guard_owner_retry(site, expected, *, company_id, user):
    """Fence a manual retry of the saved choice under the connection lock."""
    from .website_journey import current_operation
    from .website_operations import operation_summary

    latest = current_operation(site, company_id=company_id)
    if (not latest or str(latest.pk) != expected.get("operation_id")
            or str(site.configuration_version) != str(expected.get("configuration_revision"))
            or type(expected.get("operation_attempt")) is not int
            or expected.get("retry") is not True
            or any(key in expected for key in ("article_preview", "setup_consent", "goal_target"))):
        raise _changed()
    op = site.operations.select_for_update().get(pk=latest.pk)
    if (not _owner(op, site, company_id, user)
            or op.payload.get("attempt", 1) != expected["operation_attempt"]
            or op.state not in {"needs_attention", "stopped"}
            or op.receipt.get("first_article_billing") or op.receipt.get("first_article_billing_wait")
            or mapping(op.receipt.get("goal")).get("target") == "first_article_live"
            or op.receipt.get("hold_owner") or op.receipt.get("remote_outcome_unknown")
            or operation_summary(op)["receipt"].get("owner_can_retry") is not True):
        raise _changed()


def _restart(op, config, submitted):
    from .website_prepare import _adopt_source_checks, _source_recheck_values
    from .website_setup_owner_approval import require_owner_click
    from .website_goal_runner import retain_child_references

    require_owner_click(op.connection.organization)
    # Exclude only the previous failed setup from the founder status. A fresh
    # scan must rediscover the page, without an obsolete pending route or run.
    system = dict(mapping(config.article_system))
    system.pop("pending_article_system_setup", None)
    previous = submitted.get("setup_run_id")
    if previous:
        ids = article_setup_reset_excluded_run_ids(config) | {str(previous)}
        system["article_setup_reset"] = {**mapping(system.get("article_setup_reset")), "excludedRunIds": sorted(ids)}
    if system != config.article_system:
        config.article_system = system
        config.save(update_fields=["article_system", "updated_at"])

    values = _source_recheck_values(op, message="Checking your website again for an articles page.")
    receipt = values["receipt"]
    if "goal" in receipt:
        try:
            receipt["goal"] = retain_child_references(receipt["goal"], op.receipt)
        except ValueError as exc:
            raise _changed() from exc
    for key in ("failure", "failure_class", "failure_fingerprint", "failure_occurrence_id",
                "failure_taxonomy_observation", "failure_taxonomy_policy_applied", "channel_options",
                "last_error", "error_code", "source_repins", "source_wait_until", "source_changed_since_stop",
                "article_page_choice", "superseded_setup_run_id", "stop_v1", "owner_can_retry"):
        receipt.pop(key, None)
    receipt.update(reason_code="", blocked_step=None, retryable=False, dispatch_outcome="new_attempt")
    payload = values["payload"]
    payload.pop("manual_setup_example_cleanup_retry", None)
    payload.update(user_clicks=op.payload.get("user_clicks", 1) + 1,
                   last_setup_restart=submitted)
    for key, value in values.items():
        setattr(op, key, value)
    op.save(update_fields=[*values, "updated_at"])
    _adopt_source_checks(op.connection, op)


def restart(config, *, company_id, user, expected, submitted):
    """Reserve exactly one fresh scan under the existing preparation lease."""
    from .website_journey import current_operation

    site = config.website_connection
    if (site is None or not isinstance(submitted, dict)
            or set(submitted) - {"setup_run_id"} != {"operation_id", "operation_attempt"}
            or type(submitted["operation_attempt"]) is not int or submitted["operation_attempt"] < 1
            or connection_contract(expected).get("repository_id") != site.repository_id
            or any(key in expected for key in ("refresh_setup", "setup_consent", "goal_target"))):
        raise _changed()
    binding = {**expected, "domain": site.organization.domain, "github_repo": site.github_repo}
    with authority_guard(binding, action="read") as current:
        if (current.pk != site.pk or str(expected.get("configuration_revision")) != str(current.configuration_version)):
            raise _changed()
        selected = OrganizationContentConfig.objects.select_for_update().filter(
            pk=config.pk, website_connection=current, organization_id=current.organization_id).first()
        latest = current_operation(current)
        if not selected or not latest or str(latest.pk) != submitted["operation_id"]:
            raise _changed()
        op = current.operations.select_for_update().get(pk=latest.pk)
        if not _owner(op, current, company_id, user):
            raise WebsiteAuthorityError("website_owner_review_required",
                "Only the person who connected this website can restart its setup.", status=403)
        if op.payload.get("last_setup_restart") == submitted:
            return op
        if op.state not in {"stopped", "needs_attention"} or _recovery(op, selected, lock=True).get("restart_setup") != submitted:
            raise _changed()
        _restart(op, selected, submitted)
        return op
