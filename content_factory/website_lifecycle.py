"""One founder-facing operation, independent of the active preparation cohort."""
from django.conf import settings
from django.db.models import Q

from .website_contract import WebsiteAuthorityError


REMOVAL_RUNNING = ("applying", "awaiting_merge", "awaiting_deployment")
ACTIVE_RESET = ("pending", "rechecking")
LIFECYCLE_ACTIONS = frozenset(("reset", "purge", "disconnect", "reconnect", "cleanup", "remove-articles", "pause", "revoke"))


def enabled():
    """Admission switch only. In-flight jobs still reconcile when switched off."""
    return getattr(settings, "ARTICLES_WEBSITE_LIFECYCLE_ENABLED", True)


def removal_in_progress(connection):
    """Owner and worker writes must both respect an approved removal."""
    return connection.operations.filter(action="remove-articles", generation=connection.generation,
        state__in=REMOVAL_RUNNING).exists()


def guard_removal(connection):
    """Check within the caller's existing website lock before admitting a write."""
    if getattr(getattr(connection, "_state", None), "adding", None) is False and removal_in_progress(connection):
        raise WebsiteAuthorityError("website_operation_changed",
            "We're still checking a removal. Open your website to see its progress.")


def current_lifecycle(current):
    """A change already in flight owns progress, even if a later incidental read ran."""
    running = current.filter(
        Q(action="remove-articles", state__in=(*REMOVAL_RUNNING, "planning", "needs_access"))
        | Q(action="reset", state__in=ACTIVE_RESET)
        | Q(action="cleanup", state__in=("applying", "awaiting_merge", "awaiting_deployment"))
        | Q(action__in=("purge", "disconnect"), state="pending")
    ).order_by("-created_at", "-pk").first()
    return running


def project_operation(context, connection, operation):
    """Report lifecycle effects without ever turning a reset into an activation proof."""
    if not isinstance(operation, dict) or operation.get("action") not in LIFECYCLE_ACTIONS:
        return None
    action = operation["action"]
    state = operation.get("state")
    receipt = operation.get("receipt") or {}
    # Return to the usual setup plan once a reset has handed selection to the owner.
    if action == "reset" and (state == "completed" or (state == "review_required" and receipt.get("status") == "choose_page")):
        return None
    titles = {"reset": "Reset requested", "disconnect": "Disconnecting your website",
        "reconnect": "Reconnecting your website", "cleanup": "Checking website changes",
        "remove-articles": "Checking your articles", "purge": "Clearing website data",
        "pause": "Pausing publishing", "revoke": "Stopping website access"}
    finished = {"reset": "Saved setup cleared", "disconnect": "Website disconnected",
        "cleanup": "Website changes checked", "reconnect": "Website reconnected",
        "remove-articles": "Removal checked", "pause": "Publishing paused",
        "purge": "Saved website data cleared", "revoke": "Website access stopped"}
    title = titles[action]
    message = "You can leave this page. We'll keep checking."
    working = state in {"pending", "running", "rechecking", "planning", "applying", "awaiting_deployment"}
    if state == "completed":
        title = finished[action]
        message = "View your website for details."
        if action in {"disconnect", "purge", "revoke"}:
            message = "Existing articles stay on your website."
    elif working:
        if state == "rechecking":
            title = "Checking your website"
        if action == "reset":
            message = "Your articles will stay in place. You can leave this page."
    elif state == "awaiting_merge":
        title = "Waiting for approval"
        message = "The change hasn't been applied yet."
    else:
        title = "Review your website"
        message = "Check what still needs your attention."
    if action == "disconnect" and receipt.get("removal_id"):
        title = "Articles removed"
        message = ("Removal verified. Article publishing is disconnected." if state == "completed" else
            "We've checked the live site. Disconnecting publishing is still pending.")
    if action == "remove-articles" and receipt.get("message"):
        message = receipt["message"]
    if action == "reset" and state in {"review_required", "needs_attention"} and receipt.get("message"):
        message = receipt["message"]
    # The v1 done state is consumed as a publishing proof by older clients.
    # Use a stopped status for all non-activation outcomes except disconnection.
    done = action == "disconnect" and state == "completed"
    return {"version": 1, "mode": "legacy", "state": "working" if working else "done" if done else "stopped",
        "step": None, "title": title, "message": message, "action": None,
        "nextAttemptAt": (operation.get("nextAttemptAt") or operation.get("updatedAt")) if working else None,
        "companyId": str(context.company.pk), "connectionId": str(connection.pk),
        "connectionGeneration": connection.generation, "configurationRevision": connection.configuration_version,
        "operationId": operation["id"], "updatedAt": operation.get("updatedAt"),
        "evidence": [], "goalId": None, "target": None, "milestones": [], "expectedTime": None}


def project_owner(journey, context, config):
    """Append founder-only review metadata. Reads never start, advance or restart work."""
    from . import website_removal_manifest, website_reset
    connection = config.website_connection
    if not enabled():
        return
    journey["lifecycleVersion"] = 1
    if not connection or getattr(getattr(connection, "_state", None), "adding", None) is not False:
        return
    user = getattr(getattr(context, "profile", None), "user", None)
    journey.update(website_removal_manifest.capabilities(config, user=user))
    from website_adapter.leaving import offers_removal
    journey["leavesHere"] = offers_removal(connection, user)
    operation = journey.get("operation") or {}
    if operation.get("action") in LIFECYCLE_ACTIONS and operation.get("state") in {
            "pending", "running", "rechecking", "planning", "applying", "awaiting_deployment", "awaiting_merge"}:
        keep = {"github-revoke", "disconnect", "reconcile", "verify-cleanup"}
        journey["actions"] = [action for action in journey["actions"] if action["id"] in keep]
        journey["allowedActions"] = [action for action in journey["allowedActions"] if action in keep]
        journey["nextAction"] = None
        caps = journey.get("capabilities", {})
        for key in ("canScan", "canPrepare", "canPreview", "canGenerateArticle", "canOpenPublicationPr",
                    "canPublishArticle", "canMerge", "canPurge", "canCleanup"):
            if key in caps:
                caps[key] = False
        journey["resetBlocker"] = "busy"
        return
    reason = website_reset.blocker(connection, user)
    if reason:
        journey["resetBlocker"] = reason
    else:
        from .website_reset_schedule import project
        held = project(config, company_id=context.company.pk, user=user,
            can_publish=journey.get("capabilities", {}).get("canPublishArticle") is True)
        if held:
            journey["heldSchedule"] = held
        journey["resetReview"] = website_reset.review(config, user=user, company_id=context.company.pk, counts=journey)


def advance_changes(*, now, limit, connection_id):
    """Use independent due queues so a slow site cannot starve normal preparations."""
    import logging
    from .website_models import WebsiteConnectionOperation
    for action, states in (("remove-articles", (*REMOVAL_RUNNING, "planning")), ("reset", ("rechecking",))):
        try:
            rows = WebsiteConnectionOperation.objects.filter(action=action, state__in=states, next_attempt_at__lte=now)
            if connection_id:
                rows = rows.filter(connection_id=connection_id)
            identifiers = list(rows.order_by("updated_at").values_list("pk", flat=True)[:limit])
        except Exception as exc:
            # A lifecycle sweep failure cannot prevent independent revocations and cancellations.
            logging.getLogger(__name__).warning("website_lifecycle_queue_failed action=%s error=%s",
                action, type(exc).__name__)
            continue
        for pk in identifiers:
            try:
                if action == "reset":
                    from . import website_reset
                    website_reset.advance(pk)
                else:
                    from . import website_removal
                    website_removal.recheck(pk)
            except Exception as exc:
                logging.getLogger(__name__).warning("website_lifecycle_check_failed operation=%s error=%s",
                    pk, type(exc).__name__)
