"""Use only the requester's current Chat public reader for a private Roo review."""
import re

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import F
from rest_framework.exceptions import PermissionDenied

from integrations.models import SlackDmMirrorGrant
from integrations.services import slack_dm_mirror as dm, slack_member_access as member
from integrations.services.external_connectors import _connector_binding_authorized


def owner_ids(workspace, slack_user):
    """Find admission candidates only. The chosen owner must still pass chat_connection."""
    if not member.enabled():
        return []
    return list(SlackDmMirrorGrant.objects.filter(
        slack_workspace_id=workspace, slack_user_id=slack_user, user__is_active=True, user__slack_id=slack_user,
        status="active", revoked_at__isnull=True, paused_at__isnull=True,
        connection__user_id=F("user_id"), connection__organization__isnull=False,
        connection__provider="slack", connection__status__in=("connected", "syncing"),
        connection__external_account_id=workspace, connection__provider_metadata__team__id=workspace,
        connection__provider_metadata__token_source="authed_user",
        connection__provider_metadata__authed_user__id=slack_user,
    ).order_by().values_list("user_id", flat=True).distinct()[:2])


def chat_connection(owner, workspace):
    """The caller keeps an outer transaction open through each bounded Slack read.

    Chat consent proves who owns the reader. It does not grant Roo access by itself.
    Never acquire a pooled reader, refresh a credential or activate a mirror here.
    """
    if not member.enabled() or not isinstance(workspace, str) or not re.fullmatch(r"T[A-Z0-9]{1,29}", workspace):
        raise PermissionDenied("chat_reader_unavailable")
    try:
        with transaction.atomic():
            current = get_user_model().objects.select_for_update().get(pk=owner.pk)
            rows = list(SlackDmMirrorGrant.objects.filter(
                user_id=current.pk, slack_workspace_id=workspace, status="active", revoked_at__isnull=True,
            ).select_related("connection").order_by("pk")[:2])
            if (not current.is_active or current.pk != owner.pk or len(rows) != 1
                    or rows[0].user_id != current.pk or rows[0].slack_user_id != current.slack_id):
                raise PermissionDenied("chat_reader_unavailable")
            authority = dm._capture_slack_grant_api_authority(rows[0], refresh_token=False)
            # The Chat disconnect path locks the owner, all their grants, then the exact connection.
            grant, connection = dm._lock_slack_grant_api_authority(
                authority, required_scopes=member.PUBLIC_READER_SCOPES,
            )
            if (grant.pk != authority.grant_id or grant.connection_id != connection.pk
                    or grant.user_id != current.pk or connection.user_id != current.pk
                    or grant.slack_user_id != current.slack_id):
                raise PermissionDenied("chat_reader_unavailable")
            grant.user, grant.connection = current, connection
            metadata = connection.provider_metadata
            if (grant.status != "active" or grant.revoked_at or grant.paused_at
                    or grant.slack_workspace_id != workspace or connection.external_account_id != workspace
                    or not re.fullmatch(r"[UW][A-Z0-9]{1,29}", grant.slack_user_id)
                    or metadata.get("token_source") != "authed_user"
                    or metadata.get("team", {}).get("id") != workspace
                    or metadata.get("authed_user", {}).get("id") != grant.slack_user_id
                    or not member.public_reader_enabled(grant, authority=authority)
                    or not connection.organization_id
                    or not _connector_binding_authorized(current, connection.organization)):
                raise PermissionDenied("chat_reader_unavailable")
            evidence = ["mlai-chat", str(current.pk), str(grant.pk), authority.consent_generation,
                        authority.consent_version, workspace, grant.slack_user_id, authority.oauth_generation,
                        str(connection.pk), str(connection.organization_id)]
            return connection, evidence
    except (dm.SlackDmMirrorError, ObjectDoesNotExist, AttributeError, TypeError, ValueError):
        raise PermissionDenied("chat_reader_unavailable") from None
