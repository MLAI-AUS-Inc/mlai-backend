"""One-click Slack DM migration controls for Community Home."""

import logging
from urllib.parse import urlencode

from django.conf import settings
from django.db import DatabaseError
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated, Throttled, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from slack_sdk.errors import SlackApiError, SlackClientError

from core.authentication import CustomJWTAuthentication
from integrations.models import SlackDmMirrorGrant
from community_chat.models import CommunityChatDevice
from integrations.services.community_bridge.buzz import BuzzBridgeError
from integrations.services.slack_dm_mirror import (
    PUBLIC_UNREAD_SCOPES,
    REQUIRED_SCOPES,
    SlackDmMirrorCredentialError,
    SlackDmMirrorError,
    SlackSetupError,
    SlackDmMirrorAuthorizationError,
    SlackDmMirrorRateLimited,
    SlackDmMirrorUpstreamError,
    activate_connection,
    active_grant_for_user,
    backfill_grant,
    open_slack_dm,
    pause_grant,
    resume_grant,
    revoke_user_grant,
    search_slack_users,
    slack_connection_for_user,
    status_payload,
)
from integrations.views import mint_connector_connect_ticket
from integrations.services import slack_chat_setup
from integrations.services.message_sync.scheduler import BudgetDeferred

from integrations.services.slack_chat_catalog import (
    ALL_HISTORY_CONSENT,
    PRIVATE_CHANNEL_CONSENT,
)


from .authentication import (
    CommunityChatAccountAuthentication,
    CommunityChatBootstrapAuthentication,
)
from .throttles import (
    CommunityChatScopedThrottle,
    SlackSnapshotAccountThrottle,
    SlackSnapshotDeviceThrottle,
)

logger = logging.getLogger(__name__)

def _import_history_days(data, *, default=30):
    days = data.get("history_days", default)
    if type(days) is not int or days not in (0, 7, 30):
        raise ValidationError(
            {"history_days": "Choose 7 days, 30 days, or all available history (0)."}
        )
    return days


SLACK_AUTH_ERROR_CODES = frozenset(
    {
        "account_inactive",
        "invalid_auth",
        "missing_scope",
        "no_permission",
        "not_allowed_token_type",
        "not_authed",
        "org_login_required",
        "token_expired",
        "token_revoked",
    }
)


def _slack_api_error_code(exc: SlackApiError) -> str:
    response = getattr(exc, "response", None)
    try:
        return str(response.get("error") or "").strip().lower()
    except (AttributeError, TypeError):
        return ""


def _slack_api_status_code(exc: SlackApiError) -> int:
    response = getattr(exc, "response", None)
    try:
        return int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _slack_retry_after_seconds(exc: SlackApiError) -> int:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    try:
        raw_value = headers.get("Retry-After") or headers.get("retry-after") or 1
        return max(1, int(raw_value))
    except (AttributeError, TypeError, ValueError):
        return 1


def _slack_busy_detail(seconds: int) -> str:
    """A sentence the Chat composer can show as-is for a Slack rate wait."""

    unit = "second" if seconds == 1 else "seconds"
    return f"Slack is busy right now. Try again in {seconds} {unit}."


def _slack_endpoint_error_response(exc: Exception) -> Response:
    """Translate infrastructure failures without exposing provider details."""

    if isinstance(exc, DatabaseError):
        logger.warning(
            "community_chat_dependency_wait endpoint=slack_api dependency=database reason=database_unavailable"
        )
        return Response(
            {"error": "slack_storage_unavailable"},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if isinstance(exc, (BudgetDeferred, SlackDmMirrorRateLimited)):
        seconds = max(1, int(getattr(exc, "retry_after", 5) or 5))
        response = Response(
            {
                "error": "slack_rate_limited",
                "retry_after_seconds": seconds,
                "detail": _slack_busy_detail(seconds),
            },
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
        response["Retry-After"] = str(seconds)
        return response
    if isinstance(exc, SlackDmMirrorCredentialError):
        return Response(
            {"error": "slack_reauthorization_required"},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    if isinstance(exc, SlackDmMirrorUpstreamError):
        return Response(
            {"error": "slack_upstream_unavailable"},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    if isinstance(exc, SlackApiError):
        error_code = _slack_api_error_code(exc)
        if error_code in SLACK_AUTH_ERROR_CODES:
            return Response(
                {"error": "slack_reauthorization_required"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        if error_code == "ratelimited" or _slack_api_status_code(exc) == 429:
            retry_after = _slack_retry_after_seconds(exc)
            response = Response(
                {
                    "error": "slack_rate_limited",
                    "retry_after_seconds": retry_after,
                    "detail": _slack_busy_detail(retry_after),
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
            response["Retry-After"] = str(retry_after)
            return response
    if isinstance(exc, SlackClientError):
        return Response(
            {"error": "slack_upstream_unavailable"},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    raise exc


class SlackDmMirrorApiView(APIView):
    authentication_classes = (
        CommunityChatAccountAuthentication,
        CommunityChatBootstrapAuthentication,
        CustomJWTAuthentication,
    )
    permission_classes = [IsAuthenticated]
    throttle_classes = [CommunityChatScopedThrottle]
    community_chat_throttle_scope = "community_chat_home"


class SlackOwnerInventoryApiView(SlackDmMirrorApiView):
    """Keep inventory errors content-free even before method dispatch."""

    def handle_exception(self, exc):
        if isinstance(exc, Throttled):
            seconds = max(1, int(exc.wait or 1))
            response = Response(
                {"error": "inventory_rate_limited", "retry_after_seconds": seconds},
                status=429,
            )
            response["Retry-After"] = str(seconds)
            response["Cache-Control"] = "private, no-store"
            return response
        if isinstance(exc, (NotAuthenticated, AuthenticationFailed)):
            response = Response({"error": "authentication_required"}, status=401)
            response["Cache-Control"] = "private, no-store"
            return response
        return super().handle_exception(exc)

    @staticmethod
    def inventory_error_response(exc):
        payload = {"error": exc.code}
        if exc.status_code == 429:
            seconds = max(1, exc.retry_after_seconds or 5)
            payload["retry_after_seconds"] = seconds
        response = Response(payload, status=exc.status_code)
        if exc.status_code == 429:
            response["Retry-After"] = str(payload["retry_after_seconds"])
        return response


class SlackOwnerConversationView(SlackOwnerInventoryApiView):
    """Page only the requesting owner's explicitly consented Slack metadata."""

    slack_snapshot_account_throttle_scope = "community_chat_slack_snapshot_account"

    def get_throttles(self):
        if self.request.method == "PATCH":
            self.community_chat_throttle_scope = "community_chat_slack_read_receipt"
            return [CommunityChatScopedThrottle()]
        self.community_chat_throttle_scope = "community_chat_slack_snapshot_device"
        return [SlackSnapshotDeviceThrottle(), SlackSnapshotAccountThrottle()]

    def patch(self, request):
        from integrations.services.slack_owner_inventory_api import (
            InventoryError, mark_inventory_read, mark_inventory_unread,
        )

        action = request.data.get("action")
        if action not in {"mark_read", "mark_unread"}:
            return Response({"error": "inventory_action_invalid"}, status=400)
        try:
            operation = mark_inventory_read if action == "mark_read" else mark_inventory_unread
            response = Response(operation(
                request.user,
                public_key=getattr(request, "community_chat_public_key", None),
                slack_conversation_id=request.data.get("slack_conversation_id"),
            ))
        except InventoryError as exc:
            response = self.inventory_error_response(exc)
        except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError,
                SlackClientError, DatabaseError, BudgetDeferred,
                SlackDmMirrorRateLimited) as exc:
            response = _slack_endpoint_error_response(exc)
        except SlackDmMirrorAuthorizationError:
            response = Response({"error": "slack_authority_changed"}, status=403)
        except SlackDmMirrorError as exc:
            response = Response({"error": "slack_conversation_unavailable"}, status=409)
        response["Cache-Control"] = "private, no-store"
        return response

    def get(self, request):
        from integrations.services.slack_owner_inventory_api import InventoryError, conversation_page

        unread = request.query_params.get("unread_only", "0")
        if unread not in {"0", "1"}:
            return Response({"error": "inventory_filter_invalid"}, status=400)
        try:
            payload = conversation_page(
                request.user,
                public_key=getattr(request, "community_chat_public_key", None),
                limit=request.query_params.get("limit", "50"),
                cursor=request.query_params.get("cursor", ""),
                unread_only=unread == "1",
                catalog_kinds=request.headers.get("X-MLAI-Slack-Catalog-Kinds"),
            )
        except InventoryError as exc:
            response = self.inventory_error_response(exc)
        except SlackDmMirrorCredentialError:
            response = Response({"error": "slack_reauthorization_required"}, status=401)
        except SlackDmMirrorAuthorizationError:
            response = Response({"error": "slack_authority_changed"}, status=403)
        except DatabaseError:
            response = Response({"error": "slack_storage_unavailable"}, status=503)
        else:
            response = Response(payload)
        response["Cache-Control"] = "private, no-store"
        return response


class SlackOwnerConversationOpenView(SlackOwnerInventoryApiView):
    """Resolve a cached mirror or enqueue one consented source conversation."""

    community_chat_throttle_scope = "community_chat_slack_open"

    def post(self, request):
        from integrations.services.slack_owner_inventory_api import InventoryError, request_open

        try:
            status_code, payload = request_open(
                request.user,
                public_key=getattr(request, "community_chat_public_key", None),
                slack_conversation_id=request.data.get("slack_conversation_id"),
                catalog_kinds=request.headers.get("X-MLAI-Slack-Catalog-Kinds"),
            )
            response = Response(payload, status=status_code)
        except InventoryError as exc:
            response = self.inventory_error_response(exc)
        except SlackDmMirrorCredentialError:
            response = Response({"error": "slack_reauthorization_required"}, status=401)
        except SlackDmMirrorAuthorizationError:
            response = Response({"error": "slack_authority_changed"}, status=403)
        except DatabaseError:
            response = Response({"error": "slack_storage_unavailable"}, status=503)
        response["Cache-Control"] = "private, no-store"
        return response


class SlackDmMirrorView(SlackDmMirrorApiView):
    """Inspect, connect, pause, resume, or disconnect Slack DM mirroring."""

    slack_snapshot_account_throttle_scope = "community_chat_slack_snapshot_account"

    def get_throttles(self):
        if self.request.method == "GET":
            self.community_chat_throttle_scope = "community_chat_slack_snapshot_device"
            return [SlackSnapshotDeviceThrottle(), SlackSnapshotAccountThrottle()]
        if self.request.method == "PATCH" and self.request.data.get("action") == "page_history":
            self.community_chat_throttle_scope = "community_chat_slack_snapshot_device"
            return [SlackSnapshotDeviceThrottle(), SlackSnapshotAccountThrottle()]
        if self.request.method == "PATCH" and self.request.data.get("action") in {"mark_read", "mark_unread"}:
            # Background polling must not consume the user's acknowledgement budget.
            self.community_chat_throttle_scope = "community_chat_slack_read_receipt"
        return super().get_throttles()

    def get(self, request):
        if request.query_params.get("read_state") == "1":
            from integrations.services.slack_chat_read_state import read_state_page

            try:
                payload = read_state_page(
                    request.user,
                    public_key=getattr(request, "community_chat_public_key", None),
                    cursor=request.query_params.get("cursor", "0"),
                    channel_ids=(
                        request.query_params["channel_ids"].split(",")
                        if "channel_ids" in request.query_params
                        else None
                    ),
                )
            except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError) as exc:
                return _slack_endpoint_error_response(exc)
            except SlackDmMirrorError as exc:
                raise ValidationError({"slack": str(exc)}) from exc
            except (SlackClientError, DatabaseError) as exc:
                return _slack_endpoint_error_response(exc)
            response = Response(payload)
            response["Cache-Control"] = "private, no-store"
            return response
        if "channel_id" in request.query_params:
            from integrations.services.slack_chat_refresh import (
                conversation_refresh_status,
            )

            return Response(
                conversation_refresh_status(
                    request.user,
                    request.query_params["channel_id"],
                    public_key=getattr(request, "community_chat_public_key", None),
                )
            )
        response = Response(
            status_payload(
                request.user,
                authenticated_public_key=getattr(
                    request, "community_chat_public_key", None
                ),
                catalog_kinds=request.headers.get("X-MLAI-Slack-Catalog-Kinds"),
            )
        )
        response["Cache-Control"] = "private, no-store"
        return response

    def post(self, request):
        include_inventory = request.data.get("include_inventory_metadata") is True
        if include_inventory:
            from integrations.services.slack_owner_inventory import enabled as inventory_enabled

            if not inventory_enabled():
                return Response({"error": "slack_inventory_unavailable"}, status=404)
        if include_inventory and "history_days" not in request.data:
            if request.data.get("refresh_permissions") is True:
                return Response({"error": "history_days_required"}, status=400)
            grant = SlackDmMirrorGrant.objects.select_related("connection").filter(
                user=request.user, status="active", revoked_at__isnull=True,
            ).first()
            if grant is None:
                return Response({"error": "slack_inventory_unavailable"}, status=404)
            public_key = str(getattr(request, "community_chat_public_key", "") or "").lower()
            if not CommunityChatDevice.objects.filter(
                user=request.user, public_key=public_key,
                status="verified", revoked_at__isnull=True,
            ).exists():
                return Response({"error": "device_unverified"}, status=403)
            from integrations.services.slack_owner_inventory import grant_metadata_consent

            try:
                grant_metadata_consent(grant)
            except SlackDmMirrorError as exc:
                raise ValidationError({"slack": str(exc)}) from exc
            return Response(status_payload(request.user, authenticated_public_key=public_key))
        history_days = _import_history_days(request.data)
        connection = slack_connection_for_user(request.user)
        if (
            request.data.get("refresh_permissions") is not True
            and connection is not None
            and (REQUIRED_SCOPES | PUBLIC_UNREAD_SCOPES).issubset(
                set(connection.scopes or [])
            )
        ):
            try:
                slack_chat_setup.validate_connection(request.user, connection)
                grant = activate_connection(
                    connection, history_days=history_days, include_private_channels=True
                )
                if include_inventory:
                    from integrations.services.slack_owner_inventory import grant_metadata_consent
                    grant_metadata_consent(grant)
            except SlackDmMirrorError as exc:
                reason = exc.reason if isinstance(exc, SlackSetupError) else "other"
                slack_chat_setup.record_result(request.user.pk, reason)
                return Response({"error": "slack_activation_failed", "activation_error": reason,
                                 "detail": slack_chat_setup.ERRORS[reason]}, status=409)
            slack_chat_setup.record_result(request.user.pk)
            return Response(
                status_payload(
                    request.user,
                    authenticated_public_key=getattr(
                        request, "community_chat_public_key", None
                    ),
                ),
                status=status.HTTP_200_OK,
            )

        connect_url = self._authorization_url(
            request, history_days=history_days, include_inventory=include_inventory,
        )
        payload = status_payload(
            request.user,
            authenticated_public_key=getattr(
                request, "community_chat_public_key", None
            ),
        )
        payload["authorization_url"] = connect_url
        payload["consent"] = {
            "version": (
                ALL_HISTORY_CONSENT if history_days == 0 else PRIVATE_CHANNEL_CONSENT
            ),
            "summary": (
                "Import private channels, group chats and DMs visible to your Slack account into "
                "private, owner-controlled conversations in MLAI Chat. The other person "
                "or group members do not need to link Slack and cannot see your imported "
                "copy unless they link independently. "
                + (
                    "All available history is imported in the background. "
                    if history_days == 0
                    else f"The last {history_days} days are imported. "
                )
                + "This imports all eligible conversations in that window. Shared public channels appear separately. "
                "Posting from Chat to public Slack requires AI sharing because Roo can read public history. "
                "Imported private history is excluded from Roo, organization memory, public search, and analytics. "
                "Sending to a Slack conversation that includes Roo requires AI sharing. "
                "If you choose the Slack conversation inventory, its names and unread "
                "metadata may include conversations older than the selected message window."
            ),
        }
        return Response(payload, status=status.HTTP_200_OK)

    @staticmethod
    def _authorization_url(request, *, history_days=30, include_inventory=False):
        frontend = str(settings.COMMUNITY_CHAT_FRONTEND_URL).strip().rstrip("/")
        next_url = f"{frontend}/home?slack=connected&slack_history_days={history_days}&slack_private_channels=1"
        if include_inventory:
            next_url += "&slack_inventory=1"
        session = getattr(request, "community_chat_account_session", None)
        ticket = mint_connector_connect_ticket(
            request.user, "slack", next_url=next_url, session_id=str(session.pk) if session else "",
        )
        slack_chat_setup.record_result(request.user.pk)
        path = reverse("connector_connect", kwargs={"provider": "slack"})
        return request.build_absolute_uri(
            f"{path}?{urlencode({'ticket': ticket, 'next': next_url})}"
        )

    def patch(self, request):
        if request.data.get("action") == "mark_read":
            from integrations.services.slack_chat_read_state import mark_read

            try:
                return Response(
                    mark_read(
                        request.user,
                        public_key=getattr(request, "community_chat_public_key", None),
                        channel_id=request.data.get("channel_id"),
                        source_ts=request.data.get("source_ts"),
                    )
                )
            except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError) as exc:
                return _slack_endpoint_error_response(exc)
            except SlackDmMirrorError as exc:
                raise ValidationError({"slack": str(exc)}) from exc
            except (SlackClientError, DatabaseError) as exc:
                return _slack_endpoint_error_response(exc)
        if request.data.get("action") == "mark_unread":
            from integrations.services.slack_chat_read_state import mark_unread

            try:
                return Response(mark_unread(
                    request.user,
                    public_key=getattr(request, "community_chat_public_key", None),
                    channel_id=request.data.get("channel_id"),
                ))
            except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError,
                    SlackClientError, DatabaseError, BudgetDeferred,
                    SlackDmMirrorRateLimited) as exc:
                return _slack_endpoint_error_response(exc)
            except SlackDmMirrorError as exc:
                raise ValidationError({"slack": str(exc)}) from exc
        if request.data.get("action") == "page_history":
            from integrations.services.slack_history_pages import request_history_page
            from integrations.services.slack_owner_inventory_api import InventoryError
            try:
                response = Response(request_history_page(
                    request.user,
                    public_key=getattr(request, "community_chat_public_key", None),
                    channel_id=request.data.get("channel_id"),
                    request_key=request.data.get("request_key"),
                ))
                response["Cache-Control"] = "private, no-store"
                return response
            except InventoryError as exc:
                return Response({"error": exc.code}, status=exc.status_code)
            except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError,
                    SlackClientError, DatabaseError, BudgetDeferred,
                    SlackDmMirrorRateLimited) as exc:
                return _slack_endpoint_error_response(exc)
        if request.data.get("action") == "refresh_channel":
            from integrations.services.slack_chat_refresh import (
                request_conversation_refresh,
            )

            return Response(
                request_conversation_refresh(
                    request.user,
                    request.data.get("channel_id"),
                    public_key=getattr(request, "community_chat_public_key", None),
                )
            )
        grants = SlackDmMirrorGrant.objects.filter(user=request.user)
        grant = (
            grants.filter(status="active", revoked_at__isnull=True)
            .order_by("-updated_at")
            .first()
            or grants.order_by("-updated_at").first()
        )
        if grant is None:
            return Response(
                {"error": "slack_not_linked"}, status=status.HTTP_404_NOT_FOUND
            )
        action = str(request.data.get("action") or "").strip().lower()
        if action == "pause":
            pause_grant(grant)
        elif action == "resume":
            try:
                resume_grant(grant)
            except SlackDmMirrorError as exc:
                raise ValidationError({"slack": str(exc)}) from exc
        elif action == "backfill":
            try:
                backfill_grant(
                    grant,
                    history_days=_import_history_days(
                        request.data, default=grant.history_days
                    ),
                )
            except SlackDmMirrorError as exc:
                raise ValidationError({"slack": str(exc)}) from exc
        elif action == "backfill_all":
            # Compatibility for desktop releases that predate the bounded
            # import contract. The service deliberately treats this as the
            # same rolling-window rescan as `backfill`.
            try:
                backfill_grant(
                    grant,
                    full_history=True,
                    history_days=_import_history_days(
                        request.data, default=grant.history_days
                    ),
                )
            except SlackDmMirrorError as exc:
                raise ValidationError({"slack": str(exc)}) from exc
        else:
            raise ValidationError(
                {"action": "Use pause, resume, backfill, or backfill_all."}
            )
        return Response(
            status_payload(
                request.user,
                authenticated_public_key=getattr(
                    request, "community_chat_public_key", None
                ),
            )
        )

    def delete(self, request):
        revoke_user_grant(request.user)
        slack_chat_setup.record_result(request.user.pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


class SlackUserDirectoryView(SlackDmMirrorApiView):
    """Search internal human users visible to the owner's Slack token."""

    def get_throttles(self):
        if self.request.method == "GET":
            self.community_chat_throttle_scope = "community_chat_slack_directory"
        return super().get_throttles()

    def handle_exception(self, exc):
        if isinstance(exc, Throttled) and self.request.method == "GET":
            n = max(1, int(exc.wait or 1))
            return Response({"error": "slack_directory_rate_limited", "retry_after_seconds": n},
                            status=429, headers={"Retry-After": str(n), "Cache-Control": "private, no-store"})
        return super().handle_exception(exc)

    def get(self, request):
        try:
            limit = int(request.query_params.get("limit", 20))
        except (TypeError, ValueError) as exc:
            raise ValidationError({"limit": "Use a number between 1 and 50."}) from exc
        try:
            if request.query_params.get("channel_id"):
                from integrations.services.slack_mention_directory import search_workspace_mentions
                return Response(search_workspace_mentions(
                    request.user, channel_id=request.query_params["channel_id"],
                    query=request.query_params.get("q", ""), limit=limit,
                    cursor=request.query_params.get("cursor", ""),
                ))
            payload = search_slack_users(
                active_grant_for_user(request.user),
                query=request.query_params.get("q", ""),
                limit=limit,
                cursor=request.query_params.get("cursor", ""),
            )
        except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError) as exc:
            return _slack_endpoint_error_response(exc)
        except SlackDmMirrorError as exc:
            raise ValidationError({"slack": str(exc)}) from exc
        except (SlackClientError, DatabaseError, BudgetDeferred) as exc:
            return _slack_endpoint_error_response(exc)
        return Response(payload)

    def post(self, request):
        """Explicitly invite selected people after their message was sent."""
        from integrations.services.slack_mentions import invite_mentions
        from integrations.services.message_sync.scheduler import BudgetDeferred
        try:
            return Response(invite_mentions(
                active_grant_for_user(request.user),
                channel_id=request.data.get("channel_id", ""),
                user_ids=request.data.get("slack_user_ids"),
            ))
        except BudgetDeferred as exc:
            return Response({"error": "slack_rate_limited", "retry_after_seconds": exc.retry_after}, status=429, headers={"Retry-After": str(exc.retry_after)})
        except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError, SlackClientError, DatabaseError) as exc:
            return _slack_endpoint_error_response(exc)
        except SlackDmMirrorError as exc:
            raise ValidationError({"slack": str(exc)}) from exc


class SlackMentionDirectoryView(SlackDmMirrorApiView):
    """The community's people list for instant, on-device @ search.

    Served from the cached workspace snapshot: no Slack call. ``?version=``
    answers ``unchanged`` when the client already holds the current list.
    """

    community_chat_throttle_scope = "community_chat_slack_directory"

    def get(self, request):
        from integrations.services.slack_mention_directory import workspace_mention_directory
        try:
            payload = workspace_mention_directory(
                request.user, version=str(request.query_params.get("version") or "")[:64],
            )
        except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError) as exc:
            return _slack_endpoint_error_response(exc)
        except SlackDmMirrorError as exc:
            raise ValidationError({"slack": str(exc)}) from exc
        except (SlackClientError, DatabaseError, BudgetDeferred) as exc:
            return _slack_endpoint_error_response(exc)
        return Response(payload, headers={"Cache-Control": "private, no-store"})


class SlackMentionMembershipView(SlackDmMirrorApiView):
    """Channel membership for the Slack people a member shows or tags."""

    community_chat_throttle_scope = "community_chat_slack_directory"

    def post(self, request):
        from integrations.services.slack_mention_directory import workspace_mention_membership
        try:
            payload = workspace_mention_membership(
                request.user,
                channel_id=request.data.get("channel_id", ""),
                slack_user_ids=request.data.get("slack_user_ids"),
            )
        except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError) as exc:
            return _slack_endpoint_error_response(exc)
        except SlackDmMirrorError as exc:
            raise ValidationError({"slack": str(exc)}) from exc
        except (SlackClientError, DatabaseError, BudgetDeferred) as exc:
            return _slack_endpoint_error_response(exc)
        return Response(payload, headers={"Cache-Control": "private, no-store"})


class SlackDmStartView(SlackDmMirrorApiView):
    """Start a Slack IM/MPIM and return its immediately usable MLAI mirror."""

    def post(self, request):
        public_key = str(
            getattr(request, "community_chat_public_key", "") or ""
        ).strip()
        if not public_key:
            raise ValidationError(
                {
                    "device": (
                        "Use an MLAI Chat account or bootstrap session with a "
                        "verified device key."
                    )
                }
            )
        if request.data.get("action") == "delivery_receipts":
            from integrations.services.slack_dm_operations import delivery_receipts
            try:
                payload = delivery_receipts(
                    request.user, public_key.lower(), request.data.get("channel_id"),
                    request.data.get("event_ids"),
                )
            except SlackDmMirrorAuthorizationError:
                return Response({"error": "slack_authority_changed"}, status=403)
            return Response(payload, headers={"Cache-Control": "private, no-store"})
        lookup_only = request.data.get("action") == "compose_status"
        slack_user_ids = request.data.get("recipients" if lookup_only else "slack_user_ids")
        if slack_user_ids is None and request.data.get("slack_user_id"):
            slack_user_ids = [request.data.get("slack_user_id")]
        if not isinstance(slack_user_ids, list):
            raise ValidationError(
                {"slack_user_ids": "Provide a list containing one to eight users."}
            )
        try:
            grant = active_grant_for_user(request.user)
            if request.data.get("resumable") is True and settings.MESSAGE_SYNC_DM_COMPOSE_ENABLED:
                from integrations.services.slack_dm_operations import request_compose
                code, payload = request_compose(
                    grant, public_key, slack_user_ids, request.data.get("request_id"), lookup_only=lookup_only,
                )
                return Response(payload, status=code, headers={"Cache-Control": "private, no-store"})
            if lookup_only or request.data.get("request_id"):
                return Response({"error": "dm_request_unavailable"}, status=409)
            payload = open_slack_dm(
                grant,
                slack_user_ids=slack_user_ids,
                authenticated_public_key=public_key,
            )
        except (SlackDmMirrorCredentialError, SlackDmMirrorUpstreamError) as exc:
            return _slack_endpoint_error_response(exc)
        except BuzzBridgeError as exc:
            retryable = not exc.permanent
            request_id = getattr(request, "request_id", "")
            logger.warning(
                "slack_dm_open_relay_failed request_id=%s retryable=%s error_type=%s",
                request_id, retryable, type(exc).__name__,
            )
            return Response(
                {
                    "error": "slack_dm_relay_unavailable",
                    "detail": (
                        "Chat couldn't open this Slack conversation. Try sending again in a moment."
                        if retryable else
                        "Chat couldn't connect this Slack conversation."
                    ),
                    "request_id": request_id,
                },
                status=(
                    status.HTTP_503_SERVICE_UNAVAILABLE if retryable
                    else status.HTTP_502_BAD_GATEWAY
                ),
                headers={"Retry-After": "2"} if retryable else {},
            )
        except SlackDmMirrorError as exc:
            raise ValidationError(
                {
                    "slack": str(exc),
                    "code": getattr(exc, "code", "slack_dm_mirror_error"),
                    # Chat shows `detail` as-is; without it members saw the code.
                    "detail": str(exc),
                }
            ) from exc
        except (SlackClientError, DatabaseError, BudgetDeferred) as exc:
            # Our own Slack budget can defer the users.info/conversations.open
            # calls; answer a retryable 429 instead of an uncaught 500.
            return _slack_endpoint_error_response(exc)
        return Response(payload, status=status.HTTP_200_OK)


class SlackAgentBotsView(SlackDmMirrorApiView):
    """List the caller's own personal agent bots reachable through their Slack mirror.

    Bots are operator-configured (``SLACK_AGENT_BOTS``) and owner-scoped; other
    owners' bots are never listed. Open a DM with one through ``slack/dms/``.
    """

    def get(self, request):
        from integrations.services.slack_agent_bots import owner_payload

        grant = (
            SlackDmMirrorGrant.objects.filter(user=request.user, revoked_at__isnull=True)
            .order_by("-updated_at")
            .first()
        )
        workspace = grant.slack_workspace_id if grant is not None else ""
        return Response(
            {
                "enabled": True,
                "slack_connected": grant is not None and grant.status == "active",
                "agents": owner_payload(request.user.pk, workspace) if workspace else [],
            },
            headers={"Cache-Control": "private, no-store"},
        )
