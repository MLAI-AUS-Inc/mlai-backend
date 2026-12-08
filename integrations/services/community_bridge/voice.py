"""Share signed Chat voice and image attachments through Slack's hosted-file API.

Slack cannot read MLAI Chat's ``/media/`` URLs (reads need member auth), so an
image posted in MLAI Chat would otherwise reach Slack as raw ``![image](url)``
text. The backend reads the signed bytes through the bridge adapter and shares
them as Slack-hosted files, which Slack previews like any uploaded image.
"""

import hashlib
import logging
import re
from datetime import datetime
from urllib.parse import urlsplit

import requests
from django.conf import settings

from integrations.services.message_sync.delivery import guard_delivery

from .buzz import BuzzBridgeClient, BuzzBridgeError

logger = logging.getLogger(__name__)

META = "buzz_voice_attachment"
IMAGE_META = "buzz_image_attachments"
# MIME type -> extensions the relay stores that image under.
IMAGE_TYPES = {
    "image/jpeg": ("jpg", "jpeg"),
    "image/png": ("png",),
    "image/gif": ("gif",),
    "image/webp": ("webp",),
}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGES = 10  # files.completeUploadExternal shares at most 10 files
MAX_IMAGE_TOTAL_BYTES = 40 * 1024 * 1024
MAX_BYTES = 44 + 300 * 32_000
DIGEST = re.compile(r"[0-9a-f]{64}")
FILE_ID = re.compile(r"F[A-Z0-9]{1,99}")
ALLOCATE = "files_getUploadURLExternal"
COMPLETE = "files_completeUploadExternal"
METHODS = frozenset({ALLOCATE, COMPLETE})


def _signed_create(event, raw):
    return (
        raw.get("kind") == 9
        and event.get("delivery_type") == "create"
        and raw.get("event_id") == event.get("source_message_id")
        and raw.get("pubkey") == event.get("source_author_id")
    )


def _imeta(raw):
    for tag in raw.get("tags") or []:
        if not isinstance(tag, list) or not tag or tag[0] != "imeta":
            continue
        parts = {}
        for part in tag[1:]:
            if not isinstance(part, str):
                continue
            key, _, value = part.partition(" ")
            if key in parts:
                parts = {}
                break
            parts[key] = value
        yield parts


def from_callback(event, raw):
    """Accept the voice metadata only from the adapter's verified create tags."""
    if not _signed_create(event, raw):
        return None
    attachments = []
    for parts in _imeta(raw):
        if parts.get("m") != "audio/wav":
            continue
        digest = parts.get("x", "")
        size = parts.get("size", "")
        url = parts.get("url", "")
        try:
            path = urlsplit(url).path
        except ValueError:
            continue
        if (
            DIGEST.fullmatch(digest)
            and re.fullmatch(r"[0-9]{1,8}", size)
            and 46 <= int(size) <= MAX_BYTES
            and parts.get("duration")
            and path == f"/media/{digest}.wav"
            and url in str(event.get("text") or "")
        ):
            attachments.append({"sha256": digest, "size": int(size), "url": url})
    return attachments[0] if len(attachments) == 1 else None


def images_from_callback(event, raw):
    """Signed images on a Chat create, in message order (at most ``MAX_IMAGES``)."""
    if not _signed_create(event, raw):
        return []
    text = str(event.get("text") or "")
    images = []
    seen = set()
    for parts in _imeta(raw):
        mime = parts.get("m", "")
        digest = parts.get("x", "")
        size = parts.get("size", "")
        url = parts.get("url", "")
        if mime not in IMAGE_TYPES or digest in seen:
            continue
        try:
            path = urlsplit(url).path
        except ValueError:
            continue
        ext = path.rsplit(".", 1)[-1] if "." in path else ""
        if (
            DIGEST.fullmatch(digest)
            and re.fullmatch(r"[0-9]{1,9}", size)
            and 1 <= int(size) <= MAX_IMAGE_BYTES
            and ext in IMAGE_TYPES[mime]
            and path == f"/media/{digest}.{ext}"
            and url in text
        ):
            seen.add(digest)
            images.append({"sha256": digest, "size": int(size), "url": url, "mime": mime, "ext": ext})
            if len(images) == MAX_IMAGES:
                break
    return images


def _valid_image(image):
    return (
        isinstance(image, dict)
        and image.get("mime") in IMAGE_TYPES
        and image.get("ext") in IMAGE_TYPES[image["mime"]]
        and isinstance(image.get("sha256"), str)
        and DIGEST.fullmatch(image["sha256"])
        and type(image.get("size")) is int
        and 1 <= image["size"] <= MAX_IMAGE_BYTES
        and isinstance(image.get("url"), str)
    )


def prepare(row, channel, client, wire):
    """Freeze the provider's file ID before the worker arms the channel share."""
    if row.source_platform != "buzz" or row.delivery_type != "create":
        return wire
    enabled = {value.strip() for value in getattr(settings, "SLACK_VOICE_UPLOAD_CHANNELS", "").split(",")}
    voice = ((row.payload or {}).get("metadata") or {}).get(META)
    if voice and channel.slack_channel_id in enabled:
        return _prepare_voice(row, channel, client, wire, voice)
    return _prepare_images(row, channel, client, wire)


def _prepare_voice(row, channel, client, wire, voice):
    from .member_delivery import MemberDeliveryRetry, text_hash

    guard_delivery(row)
    audio = BuzzBridgeClient.read_voice(
        channel_id=row.source_channel_id,
        slack_workspace_id=channel.slack_workspace_id,
        slack_channel_id=channel.slack_channel_id,
        event_id=row.source_message_id,
        author_id=(row.payload or {}).get("source_author_id"),
        sha256=voice["sha256"],
        size=voice["size"],
    )
    if len(audio) != voice["size"] or hashlib.sha256(audio).hexdigest() != voice["sha256"]:
        raise MemberDeliveryRetry("voice_audio_integrity_failed")
    file_id = _upload(row, client, "Voice message.wav", audio)
    guard_delivery(row)
    kwargs = dict(wire["kwargs"])
    url = voice["url"]
    own_lines = {url, f"[Voice message]({url})"}
    kwargs["text"] = "\n".join(
        line for line in kwargs["text"].split("\n") if line.strip() not in own_lines
    ).strip()
    return {**wire, "kwargs": kwargs, "text_hash": text_hash(kwargs["text"]), "voice_file_id": file_id}


def _prepare_images(row, channel, client, wire):
    """Upload each signed image; any image that cannot be uploaded stays a link.

    An image is never worth holding back the message: if the adapter, Slack's
    upload API or the poster's ``files:write`` scope is unavailable, the
    message is posted as text exactly as before.
    """
    images = ((row.payload or {}).get("metadata") or {}).get(IMAGE_META)
    if not isinstance(images, list) or not images:
        return wire

    from slack_sdk.errors import SlackApiError

    from .member_delivery import MemberDeliveryRetry, MemberDeliveryUnavailable, text_hash

    uploaded = []
    total = 0
    for image in images[:MAX_IMAGES]:
        if not _valid_image(image) or total + image["size"] > MAX_IMAGE_TOTAL_BYTES:
            continue
        guard_delivery(row)
        try:
            data = BuzzBridgeClient.read_image(
                channel_id=row.source_channel_id,
                slack_workspace_id=channel.slack_workspace_id,
                slack_channel_id=channel.slack_channel_id,
                event_id=row.source_message_id,
                author_id=(row.payload or {}).get("source_author_id"),
                sha256=image["sha256"],
                size=image["size"],
                mime=image["mime"],
                ext=image["ext"],
            )
            if len(data) != image["size"] or hashlib.sha256(data).hexdigest() != image["sha256"]:
                raise MemberDeliveryRetry("image_integrity_failed")
            filename = f"image.{image['ext']}"
            file_id = _upload(row, client, filename, data, label="image")
        except (BuzzBridgeError, MemberDeliveryRetry, MemberDeliveryUnavailable, SlackApiError) as error:
            logger.warning(
                "community_bridge.image_upload_skipped",
                extra={"delivery_id": str(getattr(row, "pk", "")), "reason": type(error).__name__,
                       "code": str(getattr(error, "code", "") or "")},
            )
            if isinstance(error, MemberDeliveryUnavailable):
                break  # the poster cannot upload at all; keep every image as a link
            continue
        total += image["size"]
        uploaded.append({"id": file_id, "title": "Image", "url": image["url"]})
    if not uploaded:
        return wire

    guard_delivery(row)
    kwargs = dict(wire["kwargs"])
    kwargs["text"] = strip_image_links(kwargs["text"], [item["url"] for item in uploaded])
    return {
        **wire,
        "kwargs": kwargs,
        "text_hash": text_hash(kwargs["text"]),
        "voice_file_id": uploaded[0]["id"],
        "hosted_files": [{"id": item["id"], "title": item["title"]} for item in uploaded],
    }


def strip_image_links(text, urls):
    """Drop ``![alt](url)`` (and bare ``url``) for images Slack now hosts."""
    lines = []
    for line in str(text or "").split("\n"):
        cleaned = line
        for url in urls:
            cleaned = re.sub(r"!\[[^\]\n]*\]\(" + re.escape(url) + r"\)", "", cleaned)
        if (not cleaned.strip() and line.strip()) or cleaned.strip() in urls:
            continue
        lines.append(cleaned.rstrip() if cleaned != line else line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


CHAT_IMAGE_LINK = re.compile(
    r"!\[[^\]\n]*\]\((https?://[^)\s]+/media/[0-9a-f]{64}\.(?:jpe?g|png|gif|webp))\)"
)


def edit_text(text, link):
    """Keep an edited hosted-image share free of the image markdown it replaced."""
    destination = getattr(link, "destination_payload", None) or {}
    if not destination.get("voice_file_id"):
        return text
    return strip_image_links(text, [match.group(1) for match in CHAT_IMAGE_LINK.finditer(str(text or ""))])


def _upload(row, client, filename, data, *, label="voice"):
    from .member_delivery import MemberDeliveryRetry

    ticket = client.voice_call(ALLOCATE, filename=filename, length=len(data))
    file_id, upload_url = ticket.get("file_id"), ticket.get("upload_url")
    if not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id) or not isinstance(upload_url, str):
        raise MemberDeliveryRetry(f"invalid_{label}_upload_ticket")
    destination = urlsplit(upload_url)
    if (
        destination.netloc != "files.slack.com"
        or destination.scheme != "https"
        or not destination.path.startswith("/upload/")
        or destination.fragment
    ):
        raise MemberDeliveryRetry(f"invalid_{label}_upload_destination")
    guard_delivery(row)
    try:
        with requests.post(
            upload_url,
            data=data,
            headers={"Content-Type": "application/octet-stream"},
            allow_redirects=False,
            stream=True,
            timeout=(4, 12 if label == "voice" else 30),
        ) as response:
            if response.status_code != 200:
                raise MemberDeliveryRetry(f"{label}_byte_upload_failed")
    except requests.RequestException:
        raise MemberDeliveryRetry(f"{label}_byte_upload_failed") from None
    return file_id


def message_has_file(message, file_id):
    return file_id in file_ids(message)


def file_ids(message):
    if not isinstance(message, dict) or not isinstance(message.get("files"), list):
        return []
    return [
        item["id"] for item in message["files"]
        if isinstance(item, dict) and isinstance(item.get("id"), str) and FILE_ID.fullmatch(item["id"])
    ][:20]


def is_audio_share(event):
    from community_chat.slack_file_streams import SLACK_AUDIO_FILETYPES

    files = event.get("files")
    return isinstance(files, list) and any(
        isinstance(item, dict)
        and (
            str(item.get("mimetype") or "").lower().startswith("audio/")
            or str(item.get("filetype") or "").lower() in SLACK_AUDIO_FILETYPES
            or item.get("media_display_type") == "audio"
        )
        for item in files
    )


def share(client, wire):
    files = wire.get("hosted_files") or [{"id": wire["voice_file_id"], "title": "Voice message.wav"}]
    options = {"channel_id": wire["kwargs"]["channel"], "files": files}
    if wire["kwargs"]["text"]:
        options["initial_comment"] = wire["kwargs"]["text"]
    if wire["parent"]:
        options["thread_ts"] = wire["parent"]
    client.voice_call(COMPLETE, **options)


def reconcile(client, channel, actor, wire, attempt):
    """Require an exact posted file, author and thread; never resend on absence."""
    from .member_attempts import _post_read_info, actor_proven
    from .member_delivery import MemberDeliveryDeferred, MemberDeliveryUnavailable, TS

    try:
        started = datetime.fromisoformat(attempt["started_at"])
        if started.tzinfo is None:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise MemberDeliveryUnavailable("invalid_voice_attempt") from None

    options = {
        "channel": channel.slack_channel_id,
        "oldest": str(max(0, started.timestamp() - 10)),
        "limit": 100,
    }
    parent = wire["parent"]
    method = "conversations_replies" if parent else "conversations_history"
    if parent:
        options["ts"] = parent
    response = client.call(method, **options)
    messages = response.get("messages")
    if response.get("ok") is not True or not isinstance(messages, list):
        raise MemberDeliveryDeferred(60)
    response_channel = response.get("channel", channel.slack_channel_id)
    if isinstance(response_channel, dict):
        response_channel = response_channel.get("id")
    if response_channel != channel.slack_channel_id:
        raise MemberDeliveryDeferred(60)
    _post_read_info(client)
    matches = [
        item for item in messages
        if message_has_file(item, wire["voice_file_id"])
        and actor_proven(item, actor)
        and TS.fullmatch(str(item.get("ts") or ""))
        and (item.get("thread_ts") or "") == parent
        and item["ts"] != parent
    ]
    if len(matches) != 1:
        raise MemberDeliveryDeferred(60, reason="voice_share_not_yet_observed")
    return {
        "ok": True, "channel": channel.slack_channel_id, "ts": matches[0]["ts"],
        "message": matches[0],
    }
