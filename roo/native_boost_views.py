"""Relay-only endpoints that charge and refund native MLAI Chat boost posts.

``POST /api/v1/points/boost-posts/native-admissions/`` and
``POST /api/v1/points/boost-posts/native-admissions/refund/`` (both with the
trailing slash). Both need ``Bearer COMMUNITY_CHAT_BOOST_SERVICE_TOKEN``.
"""

import re
from urllib.parse import urlparse

from uuid import UUID

from django.conf import settings
from django.db import transaction
from core.permissions import HasStrictRooApiKey
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .native_boost import (
    HEX64,
    InvalidNativeBoostError,
    NativeBoostConflictError,
    NativeBoostPostAdmissionService,
)
from .permissions import HasChatBoostServiceToken, IdempotencyConflictError

DECISION_HTTP = {
    "disabled": status.HTTP_200_OK,
    "insufficient_points": status.HTTP_402_PAYMENT_REQUIRED,
    "member_unlinked": status.HTTP_404_NOT_FOUND,
    "refunded": status.HTTP_409_CONFLICT,
    "voided": status.HTTP_409_CONFLICT,
}


def _response(event_id, body, http_status):
    response = Response(
        {**body, "event_id": event_id, "relay_url": settings.COMMUNITY_CHAT_RELAY_URL},
        status=http_status,
    )
    response["Cache-Control"] = "no-store"
    return response


def _invalid(event_id, message, *, code="invalid_post", http_status=status.HTTP_400_BAD_REQUEST):
    return _response(event_id, {"status": "invalid_post", "code": code, "message": message}, http_status)


def _text(request, key):
    value = request.data.get(key) if hasattr(request.data, "get") else None
    return value if isinstance(value, str) else ""


def _relay_host(url):
    try:
        return urlparse(url).hostname or ""
    except ValueError:
        return ""


def _relay_mismatch(request):
    """Whether the relay named a different community host than ours.

    Only the host is compared, as the relay does, so a trailing slash, a path
    or letter case in ``MLAI_CHAT_BOOST_RELAY_URL`` cannot refuse every post.
    """
    relay_url = request.data.get("relay_url") if hasattr(request.data, "get") else None
    if relay_url is None:
        return False
    if not isinstance(relay_url, str):
        return True
    expected = _relay_host(settings.COMMUNITY_CHAT_RELAY_URL)
    return not expected or _relay_host(relay_url) != expected


class _RelayBoostView(APIView):
    authentication_classes = ()
    permission_classes = (HasChatBoostServiceToken,)
    # One trusted relay posts for every member from one egress IP.
    throttle_classes = ()


class NativeBoostPostAdmissionView(_RelayBoostView):
    """Charge one native top-level boost post before the relay stores it."""

    def post(self, request):
        event_id = _text(request, "event_id")
        dry_run = request.data.get("dry_run", False) if hasattr(request.data, "get") else False
        if not isinstance(dry_run, bool):
            return _invalid(event_id, "dry_run must be a boolean")
        recap_text = request.data.get("recap_text") if hasattr(request.data, "get") else None
        if recap_text is not None and not isinstance(recap_text, str):
            return _invalid(event_id, "recap_text must be a string")
        if _relay_mismatch(request):
            return _invalid(event_id, "relay_url does not match this community")
        from .boost_verification import moderation_enabled, record_attempt

        public_key = _text(request, "public_key")
        try:
            with transaction.atomic():
                decision = NativeBoostPostAdmissionService.admit(
                    event_id=event_id,
                    public_key=public_key,
                    channel_id=_text(request, "channel_id"),
                    dry_run=dry_run,
                    **({"recap_text": recap_text} if recap_text is not None else {}),
                )
                if moderation_enabled() and not dry_run and decision.status in {"approved", "recap_approved"}:
                    record_attempt(event_id, public_key)
        except InvalidNativeBoostError as exc:
            return _invalid(event_id, str(exc))
        except (NativeBoostConflictError, IdempotencyConflictError) as exc:
            return _invalid(event_id, str(exc), code="idempotency_conflict",
                            http_status=status.HTTP_409_CONFLICT)
        if decision.status.startswith("recap_"):
            return _response(
                event_id, {"status": decision.status, "dry_run": dry_run}, status.HTTP_200_OK,
            )
        if decision.status == "disabled":
            return _response(event_id, {"status": "disabled", "dry_run": decision.dry_run}, status.HTTP_200_OK)
        if decision.status in ("member_unlinked", "refunded", "voided"):
            return _response(
                event_id,
                {"status": decision.status, "code": decision.status, "dry_run": decision.dry_run},
                DECISION_HTTP[decision.status],
            )
        body = {
            "status": decision.status,
            "charged_points": decision.charged_points,
            "base_cost_points": decision.base_cost_points,
            "discount_cost_points": decision.discount_cost_points,
            "discount_applied": decision.discount_applied,
            "balance_before": decision.balance_before,
            "new_balance": decision.new_balance,
            "ledger_entry_id": decision.ledger_entry_id,
            "idempotent_replay": decision.idempotent_replay,
            "dry_run": decision.dry_run,
        }
        if decision.status == "insufficient_points":
            body["code"] = "insufficient_points"
            body["message"] = (
                f"Insufficient Roo Points: {decision.balance_before} available, "
                f"{decision.charged_points} required"
            )
            return _response(event_id, body, status.HTTP_402_PAYMENT_REQUIRED)
        created = not decision.idempotent_replay and not decision.dry_run
        return _response(event_id, body, status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class NativeBoostPostRefundView(_RelayBoostView):
    """Refund a native boost charge whose post the relay did not store."""

    def post(self, request):
        event_id = _text(request, "event_id")
        if _relay_mismatch(request):
            return _invalid(event_id, "relay_url does not match this community")
        from .boost_verification import moderation_enabled, native_work

        try:
            with transaction.atomic():
                result = NativeBoostPostAdmissionService.refund(
                    event_id=event_id,
                    public_key=_text(request, "public_key"),
                    reason=_text(request, "reason"),
                )
                if moderation_enabled():
                    native_work(event_id).filter(state="awaiting_event").update(state="refunded")
        except InvalidNativeBoostError as exc:
            return _invalid(event_id, str(exc))
        except (NativeBoostConflictError, IdempotencyConflictError) as exc:
            return _invalid(event_id, str(exc), code="idempotency_conflict",
                            http_status=status.HTTP_409_CONFLICT)
        return _response(event_id, {"status": result}, status.HTTP_200_OK)


class NativeBoostVerificationView(_RelayBoostView):
    """Acknowledge a committed source independently of the Slack bridge."""

    def post(self, request):
        from .boost_verification import KINDS, ROOM, moderation_enabled, verify_publication

        event_id = _text(request, "event_id")
        if not moderation_enabled():
            return _response(event_id, {"status": "unavailable"}, status.HTTP_503_SERVICE_UNAVAILABLE)
        if not hasattr(request.data, "get"):
            return _invalid(event_id, "invalid committed boost reference")
        public_key = _text(request, "public_key")
        channel = _text(request, "channel_id")
        sequence, kind = request.data.get("sequence"), request.data.get("kind")
        recap, deleted, first_seen, agent = (
            request.data.get(key) for key in ("recap", "deleted", "first_seen", "agent")
        )
        try:
            epoch = str(UUID(_text(request, "epoch")))
        except ValueError:
            return _invalid(event_id, "epoch is invalid")
        if (
            not HEX64.fullmatch(event_id) or not HEX64.fullmatch(public_key)
            or channel != ROOM or channel != settings.COMMUNITY_CHAT_BOOST_CHANNEL_ID
            or not _text(request, "relay_url") or _relay_mismatch(request)
            or type(sequence) is not int or not 0 < sequence < 2**63
            or type(kind) is not int or kind not in KINDS
            or any(type(value) is not bool for value in (recap, deleted, first_seen, agent))
        ):
            return _invalid(event_id, "invalid committed boost reference")
        result = verify_publication(
            event_id=event_id, public_key=public_key, channel=channel, sequence=sequence,
            epoch=epoch, recap=recap, deleted=deleted, first_seen=first_seen, agent=agent,
        )
        http_status = status.HTTP_503_SERVICE_UNAVAILABLE if result == "mapping_unavailable" else status.HTTP_200_OK
        return _response(event_id, {"status": result}, http_status)


class NativeBoostSlackRemovalView(APIView):
    """Provide Roo one exact Slack target after the original is gone in Chat."""

    authentication_classes = ()
    permission_classes = (HasStrictRooApiKey,)

    def post(self, request):
        from .boost_verification import confirm_slack_removal, moderation_enabled, pending_slack_removals

        if _text(request, "operation") == "claim":
            return Response({"jobs": pending_slack_removals() if moderation_enabled() else []})
        event_id = _text(request, "event_id")
        timestamp = _text(request, "slack_ts")
        if not moderation_enabled() or not HEX64.fullmatch(event_id) or not re.fullmatch(r"\d{8,}\.\d+", timestamp):
            return Response({"status": "invalid"}, status=400)
        if not confirm_slack_removal(event_id, timestamp):
            return Response({"status": "unverified"}, status=409)
        return Response({"status": "confirmed"})


class BoostModerationAlertView(APIView):
    """Queue a private alert for a verified Slack moderation outcome."""

    authentication_classes = ()
    permission_classes = (HasStrictRooApiKey,)

    def post(self, request):
        from .boost_verification import SLACK_ROOM, WORKSPACE, moderation_enabled, record_alert

        reason = _text(request, "reason")
        reference = _text(request, "root_message_ts")
        if (
            _text(request, "channel_id") != SLACK_ROOM or _text(request, "workspace_id") != WORKSPACE
            or not re.fullmatch(r"\d{8,}\.\d+", reference)
            or reason not in {"blocked", "delete_failed", "mirror_removal_pending"}
        ):
            return Response({"status": "invalid"}, status=400)
        if not moderation_enabled():
            return Response({"status": "unavailable"}, status=503)
        record_alert("slack", reference, reason)
        return Response({"status": "queued"})


class NativeBoostSlackRouteView(APIView):
    """Read the existing native decision before Roo classifies a Slack root."""

    authentication_classes = ()

    permission_classes = (HasStrictRooApiKey,)

    def get(self, request):
        from integrations.models import CommunityBridgeChannel
        from .native_boost import native_boost_route, native_origin_for_slack_root

        workspace = request.query_params.get("workspace_id", "")
        channel = request.query_params.get("channel_id", "")
        ts = request.query_params.get("root_message_ts", "")
        author = request.query_params.get("poster_slack_id", "")
        if (not re.fullmatch(r"\d{8,}\.\d+", ts) or not re.fullmatch(r"U[A-Z0-9]+", author)
                or not CommunityBridgeChannel.objects.filter(
                    slack_workspace_id=workspace, slack_channel_id=channel, enabled=True,
                    destination_platform="buzz",
                    destination_channel_id=settings.COMMUNITY_CHAT_BOOST_CHANNEL_ID,
                ).exists()):
            return Response({"route": None}, headers={"Cache-Control": "no-store"})

        event_id, pending = native_origin_for_slack_root(
            channel_id=channel, root_message_ts=ts, poster_slack_id=author,
        )
        route = "pending" if pending else native_boost_route(event_id)
        return Response({"route": route}, headers={"Cache-Control": "no-store"})
