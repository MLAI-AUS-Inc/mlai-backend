"""Authority reserved for personal, single-channel Roo reviews."""

from django.conf import settings

from .policy import HERMES_APP_ID as APP_ID, AgentPermissionDenied, canonical_hash
from .sources import RESOURCE_RE


TOOL_AUDIENCE = APP_ID + "-tools"
MODEL_AUDIENCE = APP_ID + "-model"
REVIEW = frozenset({"messages:read", "tasks:read", "tasks:write"})
RECURRING = REVIEW | {"responsibilities:read", "responsibilities:write"}
READ_TOOLS = ("list_channels", "read_channel", "read_thread", "search_messages")
INSTALLATION = {
    "installation__app_id": APP_ID,
    "installation__runtime": "hermes",
    "installation__organization_id__isnull": True,
    "installation__community_id__isnull": True,
}


def account_binding(grant, resource):
    """Pin the linked personal account and consent generation, never its token."""
    from integrations.models import ExternalServiceConnection, ExternalServiceProvider, ExternalServiceConnectionStatus
    from integrations.services.slack_oauth_authority import current_slack_oauth_generation
    owner_id = grant.installation.owner_id
    workspace = resource.split(":")[1]
    accounts = ExternalServiceConnection.objects.filter(
        user_id=owner_id, organization__isnull=True, provider=ExternalServiceProvider.SLACK,
        external_account_id=workspace,
        status__in=(ExternalServiceConnectionStatus.CONNECTED, ExternalServiceConnectionStatus.SYNCING),
    ).values_list("provider_metadata__authed_user__id", flat=True).distinct()[:2]
    identities = list(accounts)
    if len(identities) != 1 or not identities[0]:
        raise AgentPermissionDenied("slack_account_unavailable")
    return canonical_hash([str(grant.pk), str(owner_id), resource, identities[0],
                           current_slack_oauth_generation(owner_id)])


def require_binding(grant, resource):
    from .models import AgentAuditEvent
    records = AgentAuditEvent.objects.filter(grant=grant, event_type="hermes.account_bound")
    if list(records.values_list("metadata", flat=True)[:2]) != [{"binding": account_binding(grant, resource)}]:
        raise AgentPermissionDenied("slack_account_changed")


def require_review(grant, resource, *, scheduled=False):
    installation = grant.installation
    scopes = set(grant.scopes)
    if not (settings.AGENT_RUNTIME_HERMES_TASKS_ENABLED and installation.app_id == APP_ID
            and installation.runtime == "hermes" and installation.state == "active"
            and installation.organization_id is None and installation.community_id is None
            and RESOURCE_RE.fullmatch(resource) and grant.resources == [resource]
            and scopes in (REVIEW, RECURRING)):
        raise AgentPermissionDenied("invalid_private_review")
    if scheduled and (not settings.AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED or scopes != RECURRING):
        raise AgentPermissionDenied("private_schedules_disabled")


def require_task(task, grant):
    if task is None or task.grant_id != grant.pk or task.delivery:
        raise AgentPermissionDenied("invalid_private_task")
    require_review(grant, task.resource, scheduled=task.responsibility_id is not None)


def partition(queryset, *, hermes_only):
    """Generic workers and periodic schedulers must not pick up private reviews."""
    if hermes_only:
        return queryset.filter(**{"grant__" + key: value for key, value in INSTALLATION.items()},
                               resource__startswith="slack:", delivery={})
    return queryset.exclude(grant__installation__app_id=APP_ID)
