import json
import logging

from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations.services.message_sync.inbox import enabled as message_sync_enabled, enqueue_slack_callback
from integrations.models import CommunityBridgePlatform
from integrations.services.community_bridge.buzz import BuzzBridgeClient
from integrations.services.community_bridge.native_mentions import native_mention_bindings, native_mention_tags
from integrations.services.community_bridge.slack import SlackBridgeClient
from integrations.services.community_bridge.member_channel_events import dispatch_authenticated_slack_callback
from integrations.services.community_bridge.store import ingest_inbound_event, ingest_slack_event
from integrations.services.slack_dm_mirror import ingest_mlai_dm_event, ingest_slack_dm_event
from community_chat.adapter import MembershipAdapterUnavailable


logger = logging.getLogger(__name__)


def _log_cursor_dependency_wait(exc):
    """Classify known retry dependencies without logging cursor or exception contents."""
    if isinstance(exc, DatabaseError):
        dependency, reason = "database", "database_unavailable"
    elif isinstance(exc, MembershipAdapterUnavailable):
        dependency, reason = "relay_adapter", "adapter_unavailable"
    elif type(exc) is RuntimeError and str(exc) in {
        "inbox_delivery_link_pending", "private_inbox_anchor_pending",
    }:
        dependency, reason = "bridge_delivery", "anchor_pending"
    else:
        dependency, reason = "read_cursor", "processing_unavailable"
    logger.warning(
        "community_bridge_dependency_wait endpoint=buzz_events dependency=%s reason=%s",
        dependency, reason,
    )


class SlackCommunityBridgeEventView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        signature = request.META.get("HTTP_X_SLACK_SIGNATURE", "")
        timestamp = request.META.get("HTTP_X_SLACK_REQUEST_TIMESTAMP", "")
        raw_body = request.body or b""

        if len(raw_body) > 1024 * 1024:
            return Response({"error": "payload_too_large"}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        if not SlackBridgeClient.validate_signature(raw_body, timestamp, signature):
            return Response({"error": "invalid_signature"}, status=status.HTTP_403_FORBIDDEN)

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return Response({"error": "invalid_json"}, status=status.HTTP_400_BAD_REQUEST)

        if not isinstance(payload, dict):
            return Response({"error": "invalid_payload"}, status=status.HTTP_400_BAD_REQUEST)

        if str(payload.get("type") or "").strip() == "url_verification":
            return Response({"challenge": payload.get("challenge", "")}, status=status.HTTP_200_OK)

        if message_sync_enabled():
            try:
                result = enqueue_slack_callback(payload)
            except ValueError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        else:
            result = dispatch_authenticated_slack_callback(
                payload, app_id=str(payload.get("api_app_id") or ""), received_at=timezone.now(),
                private_ingest=ingest_slack_dm_event, public_ingest=ingest_slack_event,
            )
        if result.get("status") == "community_source_pending" and not message_sync_enabled():
            return Response({"error": "community_source_pending"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        logger.info(
            "community_bridge_slack_event status=%s receipt_id=%s delivery_ids=%s",
            result.get("status"),
            result.get("receipt_id"),
            result.get("delivery_ids")
            or ([result.get("delivery_id")] if result.get("delivery_id") else []),
        )
        return Response({"ok": True, "status": result.get("status", "accepted")}, status=status.HTTP_200_OK)


class BuzzCommunityBridgeEventView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        signature = request.META.get("HTTP_X_MLAI_BRIDGE_SIGNATURE", "")
        timestamp = request.META.get("HTTP_X_MLAI_BRIDGE_TIMESTAMP", "")
        raw_body = request.body or b""
        if len(raw_body) > 256 * 1024:
            return Response(
                {"error": "payload_too_large"},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        if not BuzzBridgeClient.validate_callback_signature(raw_body, timestamp, signature):
            return Response({"error": "invalid_signature"}, status=status.HTTP_403_FORBIDDEN)

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return Response({"error": "invalid_json"}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(payload, dict):
            return Response({"error": "invalid_payload"}, status=status.HTTP_400_BAD_REQUEST)
        if payload.get("type") == "read_cursor":
            from integrations.services.message_sync.inbox_exports import accept
            try:
                result = accept(payload)
            except (ValueError, TypeError, AttributeError):
                return Response({"error": "invalid_read_cursor"}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as exc:
                _log_cursor_dependency_wait(exc)
                return Response({"error": "read_cursor_retry"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            if result.get("status") == "disabled":
                logger.info(
                    "community_bridge_dependency_wait endpoint=buzz_events dependency=configuration reason=inbox_export_disabled"
                )
                return Response({"error": "inbox_export_disabled"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            return Response({"ok": True, **result}, status=status.HTTP_200_OK)
        normalized_event = payload.get("normalized_event")
        if not isinstance(normalized_event, dict):
            return Response({"error": "invalid_payload"}, status=status.HTTP_400_BAD_REQUEST)

        private_result = ingest_mlai_dm_event(payload)
        if private_result is not None:
            return Response(
                {"ok": True, "status": private_result.get("status", "accepted")},
                status=status.HTTP_200_OK,
            )

        raw_event = payload.get("raw_payload")
        raw_event = raw_event if isinstance(raw_event, dict) else {}
        try:
            person_tags = native_mention_tags(normalized_event.get("text"), raw_event.get("tags", []))
        except ValueError:
            return Response({"error": "invalid_native_mentions"}, status=status.HTTP_400_BAD_REQUEST)
        source_metadata = normalized_event.get("metadata")
        source_metadata = source_metadata if isinstance(source_metadata, dict) else {}
        from integrations.services.community_bridge import voice

        source_metadata = {
            key: value for key, value in source_metadata.items() if key not in {voice.META, voice.IMAGE_META, voice.FILE_META}
        }
        voice_attachment = voice.from_callback(normalized_event, raw_event)
        if voice_attachment:
            source_metadata[voice.META] = voice_attachment
        image_attachments = voice.images_from_callback(normalized_event, raw_event)
        if image_attachments:
            source_metadata[voice.IMAGE_META] = image_attachments
        file_attachments = voice.files_from_callback(normalized_event, raw_event)
        if file_attachments:
            source_metadata[voice.FILE_META] = file_attachments
        normalized_event = {**normalized_event, "metadata": {
            **source_metadata, "mlai_mention_tags": person_tags,
            "mlai_mention_bindings": native_mention_bindings(
                workspace_id=getattr(settings, "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID", ""),
                text=normalized_event.get("text"), tags=person_tags,
                source_created_at=raw_event.get("created_at"),
            ),
            "slack_mention_tags": [
                tag for tag in raw_event.get("tags", [])
                if isinstance(tag, list) and tag[:1] == ["slack-mention"]
            ],
        }}

        if (normalized_event.get("delivery_type") == "create"
                and not normalized_event.get("source_parent_message_id")
                and payload.get("source_channel_id") == settings.COMMUNITY_CHAT_BOOST_CHANNEL_ID
                and raw_event.get("event_id") == normalized_event.get("source_message_id")
                and raw_event.get("kind") == 9):
            from roo.native_boost_recaps import confirm_recap_publication

            confirm_recap_publication(
                event_id=raw_event["event_id"], public_key=raw_event.get("pubkey"),
                channel_id=payload["source_channel_id"], content=normalized_event.get("text"),
            )

        result = ingest_inbound_event(
            source_platform=CommunityBridgePlatform.BUZZ,
            receipt_key=str(payload.get("receipt_key") or ""),
            source_channel_id=str(payload.get("source_channel_id") or ""),
            event_type=str(payload.get("event_type") or ""),
            normalized_event=normalized_event,
            raw_payload=(
                payload.get("raw_payload")
                if isinstance(payload.get("raw_payload"), dict)
                else {}
            ),
        )
        logger.info(
            "community_bridge_buzz_event status=%s receipt_id=%s delivery_id=%s",
            result.get("status"),
            result.get("receipt_id"),
            result.get("delivery_id"),
        )
        return Response({"ok": True, "status": result.get("status", "accepted")}, status=status.HTTP_200_OK)


class SlackBridgeImageView(APIView):
    """Serve one MLAI Chat image to Slack's image block fetcher.

    The token is signed by the backend when it posts the Slack message and names
    one image on one signed Chat message in a currently linked public channel;
    the bridge adapter re-checks all of that before returning the bytes.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        from django.core import signing
        from django.http import HttpResponse

        from integrations.services.community_bridge import voice
        from integrations.services.community_bridge.buzz import BuzzBridgeError, BuzzBridgePermanentError

        try:
            content, mime = voice.read_linked_image(token)
        except (signing.BadSignature, KeyError, TypeError, BuzzBridgePermanentError):
            return HttpResponse(status=404)
        except BuzzBridgeError:
            return HttpResponse(status=502)
        response = HttpResponse(content, content_type=mime)
        response["Cache-Control"] = "public, max-age=86400, immutable"
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Disposition"] = "inline"
        return response


def _ranged_file_response(request, content, content_type, disposition):
    """The whole file, or one requested byte range so media players can seek."""
    import re

    from django.http import HttpResponse

    total = len(content)
    status_code, body, extra = 200, content, {}
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("Range", "").strip())
    if match and (match.group(1) or match.group(2)):
        if match.group(1):
            start = int(match.group(1))
            end = min(int(match.group(2)) if match.group(2) else total - 1, total - 1)
        else:
            start, end = max(0, total - int(match.group(2))), total - 1
        if start > end or start >= total:
            response = HttpResponse(status=416)
            response["Content-Range"] = f"bytes */{total}"
            return response
        status_code, body = 206, content[start:end + 1]
        extra["Content-Range"] = f"bytes {start}-{end}/{total}"
    response = HttpResponse(body, content_type=content_type, status=status_code)
    for key, value in extra.items():
        response[key] = value
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, max-age=86400, immutable"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = disposition
    return response


class SlackBridgeFileView(APIView):
    """Open one MLAI Chat file (video, document, WebP, audio) from a Slack link.

    Used when the file could not be uploaded to Slack. The token names one file
    on one signed Chat message in a linked channel; the bridge adapter re-checks
    all of that before returning the bytes. Video, audio and raster images play
    inline (no script can run in them: fixed type, nosniff, no script
    source); every other type downloads in a sandbox.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        from urllib.parse import quote

        from django.core import signing
        from django.http import HttpResponse

        from integrations.services.community_bridge import voice
        from integrations.services.community_bridge.buzz import BuzzBridgeError, BuzzBridgePermanentError

        try:
            content, mime, name = voice.read_linked_file(token)
        except (signing.BadSignature, KeyError, TypeError, BuzzBridgePermanentError):
            return HttpResponse(status=404)
        except BuzzBridgeError:
            return HttpResponse(status=502)
        inline = voice.shows_inline(mime)
        ascii_name = "".join(char if 32 <= ord(char) < 127 and char not in '"\\' else "_" for char in name)
        disposition = (
            f'{"inline" if inline else "attachment"}; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(name, safe='')}"
        )
        response = _ranged_file_response(
            request, content, mime if inline else "application/octet-stream", disposition,
        )
        # A sandboxed page has no origin, so the browser's own player would ask
        # this server for the file cross-origin and be refused: media and images
        # keep their origin. Anything else downloads and stays sandboxed.
        policy = "default-src 'none'; media-src 'self'; img-src 'self'"
        response["Content-Security-Policy"] = policy if inline else f"{policy}; sandbox"
        return response


class SlackBridgeVoiceView(APIView):
    """Play one MLAI Chat voice note from a Slack link.

    Used when the voice note could not be uploaded to Slack as a file. The
    token is signed by the backend when it posts the Slack message and names one
    voice note on one signed Chat message in a linked channel; the bridge
    adapter re-checks all of that before returning the bytes. Supports one byte
    range so Safari's player can seek.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        from django.core import signing
        from django.http import HttpResponse

        from integrations.services.community_bridge import voice
        from integrations.services.community_bridge.buzz import BuzzBridgeError, BuzzBridgePermanentError

        try:
            audio = voice.read_linked_voice(token)
        except (signing.BadSignature, KeyError, TypeError, BuzzBridgePermanentError):
            return HttpResponse(status=404)
        except BuzzBridgeError:
            return HttpResponse(status=502)
        return _ranged_file_response(request, audio, "audio/wav", 'inline; filename="Voice message.wav"')
