"""Current topic choices for a manual discovery and its founder handoff."""
from uuid import NAMESPACE_URL, uuid5

from django.db.models import Q

from workflow_runs.models import ContentFactoryRun

from .research_workspace import current_research_runs, research_paused

# An article keeps our own name for it only until the worker's first report calls it "direct_generate".
STARTED_ARTICLES = ("article_generation", "direct_generate")


def selection_started(run):
    """The founder already used this research through the article form or topic confirmation."""
    return ContentFactoryRun.objects.filter(
        organization_id=run.organization_id, workflow__in=(*STARTED_ARTICLES, "confirmed_topic"),
    ).filter(Q(run_request__source_run_id=run.run_id) | Q(run_request__sourceRunId=run.run_id)).exists()


def pending_selection(config):
    """Return the latest manual run only while its original choices can still be selected."""
    from .founder_journey_alerts import is_automation_research, is_scheduler_run
    from .vibe_marketing_views import _topic_selection_candidates_for_source

    if research_paused(config):
        return None
    rows = ContentFactoryRun.objects.filter(organization_id=config.organization_id, workflow="auto_discovery")
    run = current_research_runs(rows, config).order_by("-created_at", "-pk").first()
    if (run is None or run.status != "awaiting_confirmation" or is_automation_research(run)
            or is_scheduler_run(run) or (run.run_request or {}).get("notification_context") or selection_started(run)):
        return None
    choices = [candidate for candidate in _topic_selection_candidates_for_source(config.organization, config, run.run_id)
               if candidate.get("sourceRunId") == run.run_id]
    return (run, choices) if choices else None


def pending_discovery(config):
    selection = pending_selection(config)
    return selection[0] if selection else None


def selection_request_id(organization_id, run_id):
    """One explicit selection intent survives a reopened handoff or concurrent tabs."""
    return str(uuid5(NAMESPACE_URL, f"mlai:discovery-selection:{organization_id}:{run_id}"))


def previously_started_article(config, source_id, candidate_id, request_id, user):
    """Read an already accepted choice for this requester, including legacy HTTP clients."""
    from core.actor_ids import actor_ids_for_user

    return ContentFactoryRun.objects.filter(
        organization_id=config.organization_id, workflow__in=STARTED_ARTICLES,
        run_request__source_run_id=source_id, run_request__client_request_id=request_id,
        run_request__topic_candidate_id=candidate_id, slack_user_id__in=actor_ids_for_user(user),
    ).only("run_id", "status").first()


def may_notify(config, run, user, channel):
    """Manual research reminders reach the requester only: their MLAI Chat DM, and email on a verified, enabled research route."""
    from core.actor_ids import actor_ids_for_user
    from system_email.api import _suppressed
    from .models import NotificationChannel, NotificationConsentState
    from .run_ownership import owner_receipt

    if channel not in {"email", "dm"}:
        return False
    if channel == "email" and not getattr(user, "email_verified_at", None):
        return False
    request = run.run_request or {}
    principal = (owner_receipt(run) or {}).get("identity", {}).get("principal", {})
    issued_to = principal.get("user_id") or request.get("roo_points_requested_by_user_id")
    if issued_to is not None:
        if str(issued_to) != str(user.pk):
            return False
    elif (run.slack_user_id or request.get("slack_user_id")) not in actor_ids_for_user(user):
        return False
    if channel == "dm":
        # The MLAI Chat DM goes only to the requester's own signed-in devices.
        return True
    address = str(user.email or "").strip().lower()
    return bool(address and NotificationChannel.objects.filter(
        organization_id=config.organization_id, user=user, channel_type="email", route_id__iexact=address,
        consent_state=NotificationConsentState.ACTIVE, delivery_enabled=True, verified_at__isnull=False,
    ).exists() and not _suppressed(address))
