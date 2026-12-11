"""Share signed Chat voice and image attachments through Slack's hosted-file API.

Slack cannot read MLAI Chat's ``/media/`` URLs (reads need member auth), so an
image posted in MLAI Chat would otherwise reach Slack as raw ``![image](url)``
text. For images, the backend posts Slack image blocks whose URL is a signed
backend link (``bridge/slack-image/<token>``); that view reads the signed bytes
through the bridge adapter, so Slack can show the preview without member auth
and without any extra Slack scope.

Voice notes upload to Slack as a native audio file when the poster may upload
(the bridge bot, or a member whose Slack grant has ``files:write``). Otherwise,
or if Slack refuses the upload for a permanent reason, the message carries a
signed backend link (``bridge/slack-voice/<token>``) that plays the recording
in any browser. Either way Slack never gets the Chat ``/media/`` link it cannot
open.
"""

import hashlib
import re
from datetime import datetime
from urllib.parse import urlsplit

import requests
from django.conf import settings

from integrations.services.message_sync.delivery import guard_delivery

from .buzz import BuzzBridgeClient, BuzzBridgeError

META = "buzz_voice_attachment"
IMAGE_META = "buzz_image_attachments"
# MIME type -> extensions the relay stores that image under.
IMAGE_TYPES = {
    "image/jpeg": ("jpg", "jpeg"),
    "image/png": ("png",),
    "image/gif": ("gif",),
    "image/webp": ("webp",),
}
# Slack image blocks render PNG, JPEG and GIF; other images stay links.
BLOCK_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif"})
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGES = 10
IMAGE_TOKEN_SALT = "community-bridge-slack-image-v1"
VOICE_TOKEN_SALT = "community-bridge-slack-voice-v1"
VOICE_LINK_LABEL = ":studio_microphone: Play voice message"
# Slack refusals that will not change on retry: post the signed link instead.
PERMANENT_UPLOAD_ERRORS = frozenset({
    "missing_scope", "not_allowed_token_type", "no_permission", "restricted_action",
})
SECTION_LIMIT = 3000  # Slack section text limit
MAX_BLOCKS = 50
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


def upload_channels():
    """Slack channels where voice notes upload as native files.

    ``SLACK_VOICE_UPLOAD_CHANNELS`` empty means every linked channel, a comma
    list limits uploads to those channels, and ``off`` turns uploads off. Channels without uploads still get the signed playable link.
    Returns ``None`` for "every channel".
    """
    raw = str(getattr(settings, "SLACK_VOICE_UPLOAD_CHANNELS", "") or "").strip()
    if raw.lower() == "off":
        return frozenset()
    if not raw:
        return None
    return frozenset(value.strip() for value in raw.split(",") if value.strip())


def _can_upload(client):
    check = getattr(client, "can_upload_files", None)
    return bool(check()) if callable(check) else False


def _valid_voice(voice):
    return (
        isinstance(voice, dict)
        and isinstance(voice.get("sha256"), str)
        and DIGEST.fullmatch(voice["sha256"])
        and type(voice.get("size")) is int
        and 46 <= voice["size"] <= MAX_BYTES
        and isinstance(voice.get("url"), str)
    )


def prepare(row, channel, client, wire):
    """Freeze the provider's file ID before the worker arms the channel share."""
    if row.source_platform != "buzz" or row.delivery_type != "create":
        return wire
    voice = ((row.payload or {}).get("metadata") or {}).get(META)
    if _valid_voice(voice):
        allowed = upload_channels()
        if (allowed is None or channel.slack_channel_id in allowed) and _can_upload(client):
            from slack_sdk.errors import SlackApiError

            from .member_delivery import MemberDeliveryUnavailable

            try:
                return _prepare_voice(row, channel, client, wire, voice)
            except SlackApiError as error:
                code = str((getattr(error, "response", None) or {}).get("error") or "")
                if code not in PERMANENT_UPLOAD_ERRORS:
                    raise
            except MemberDeliveryUnavailable as error:
                if "voice_upload_scope_unavailable" not in str(error):
                    raise
        wire = _link_voice(row, channel, wire, voice)
    return _prepare_images(row, channel, client, wire)


def _voice_lines(text, url):
    """Indexes of the lines that are only this voice note's Chat link."""
    pattern = re.compile(r"\[Voice message\]\(<?" + re.escape(url) + r">?\)|<?" + re.escape(url) + r">?")
    return [index for index, line in enumerate(str(text or "").split("\n")) if pattern.fullmatch(line.strip())]


def _link_voice(row, channel, wire, voice):
    """Swap the Chat-only voice link for a signed link Slack members can play."""
    from .member_delivery import text_hash

    kwargs = dict(wire["kwargs"])
    lines = str(kwargs.get("text") or "").split("\n")
    own = set(_voice_lines(kwargs.get("text"), voice["url"]))
    link = f"<{voice_link(row, channel, voice)}|{VOICE_LINK_LABEL}>"
    if own:
        lines = [link if index in own else line for index, line in enumerate(lines)]
    else:
        lines.append(link)
    kwargs["text"] = "\n".join(lines).strip()
    return {**wire, "kwargs": kwargs, "text_hash": text_hash(kwargs["text"])}


def voice_link(row, channel, voice):
    """A signed, unguessable backend URL for the voice note on one signed Chat message."""
    from django.core import signing

    token = signing.dumps(
        {
            "c": str(row.source_channel_id), "w": channel.slack_workspace_id,
            "sc": channel.slack_channel_id, "e": row.source_message_id,
            "a": (row.payload or {}).get("source_author_id"),
            "s": voice["sha256"], "z": voice["size"],
        },
        salt=VOICE_TOKEN_SALT,
        compress=True,
    )
    base = str(getattr(settings, "DEFAULT_BACKEND_URL", "") or "").rstrip("/")
    return f"{base}/api/v1/integrations/bridge/slack-voice/{token}"


def read_linked_voice(token):
    """WAV bytes for a token minted by ``voice_link``; raises on any mismatch."""
    from django.core import signing

    data = signing.loads(token, salt=VOICE_TOKEN_SALT)
    voice = {"sha256": data.get("s"), "size": data.get("z"), "url": ""}
    if not _valid_voice(voice):
        raise signing.BadSignature("unsupported voice reference")
    audio = BuzzBridgeClient.read_voice(
        channel_id=data["c"], slack_workspace_id=data["w"], slack_channel_id=data["sc"],
        event_id=data["e"], author_id=data["a"], sha256=voice["sha256"], size=voice["size"],
    )
    if len(audio) != voice["size"] or hashlib.sha256(audio).hexdigest() != voice["sha256"]:
        raise BuzzBridgeError("MLAI Chat voice note did not match its message")
    return audio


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
    own = set(_voice_lines(kwargs["text"], voice["url"]))
    kwargs["text"] = "\n".join(
        line for index, line in enumerate(kwargs["text"].split("\n")) if index not in own
    ).strip()
    return {**wire, "kwargs": kwargs, "text_hash": text_hash(kwargs["text"]), "voice_file_id": file_id}


def _prepare_images(row, channel, client, wire):
    """Show each signed image as a Slack image block; the text keeps the words.

    Slack fetches the block's URL itself, so the URL is a signed backend link
    that streams the bytes from the bridge adapter. No Slack upload or scope
    is involved, so member and bot posts behave the same. Anything that cannot
    be shown this way stays a link in the text.
    """
    images = ((row.payload or {}).get("metadata") or {}).get(IMAGE_META)
    if not isinstance(images, list) or not images:
        return wire

    from .member_delivery import text_hash

    shown = []
    for image in images[:MAX_IMAGES]:
        if not _valid_image(image) or image["mime"] not in BLOCK_IMAGE_TYPES:
            continue
        shown.append((image["url"], image_link(row, channel, image)))
    if not shown:
        return wire

    kwargs = dict(wire["kwargs"])
    text = strip_image_links(kwargs.get("text", ""), [url for url, _ in shown])
    kwargs["text"] = text or "Shared an image"
    kwargs["blocks"] = message_blocks(text, [{"type": "image", "image_url": link, "alt_text": "Image"}
                                             for _, link in shown])
    return {**wire, "kwargs": kwargs, "text_hash": text_hash(kwargs["text"])}


def image_link(row, channel, image):
    """A signed, unguessable backend URL for one image on one signed Chat message."""
    from django.core import signing

    token = signing.dumps(
        {
            "c": str(row.source_channel_id), "w": channel.slack_workspace_id,
            "sc": channel.slack_channel_id, "e": row.source_message_id,
            "a": (row.payload or {}).get("source_author_id"),
            "s": image["sha256"], "z": image["size"], "m": image["mime"], "x": image["ext"],
        },
        salt=IMAGE_TOKEN_SALT,
        compress=True,
    )
    base = str(getattr(settings, "DEFAULT_BACKEND_URL", "") or "").rstrip("/")
    return f"{base}/api/v1/integrations/bridge/slack-image/{token}"


def read_linked_image(token):
    """Bytes and MIME type for a token minted by ``image_link``; raises on any mismatch."""
    from django.core import signing

    data = signing.loads(token, salt=IMAGE_TOKEN_SALT)
    image = {"sha256": data.get("s"), "size": data.get("z"), "mime": data.get("m"),
             "ext": data.get("x"), "url": ""}
    if not _valid_image(image) or image["mime"] not in BLOCK_IMAGE_TYPES:
        raise signing.BadSignature("unsupported image reference")
    content = BuzzBridgeClient.read_image(
        channel_id=data["c"], slack_workspace_id=data["w"], slack_channel_id=data["sc"],
        event_id=data["e"], author_id=data["a"], sha256=image["sha256"], size=image["size"],
        mime=image["mime"], ext=image["ext"],
    )
    if len(content) != image["size"] or hashlib.sha256(content).hexdigest() != image["sha256"]:
        raise BuzzBridgeError("MLAI Chat image did not match its message")
    return content, image["mime"]


def message_blocks(text, image_blocks):
    """Section blocks for the words (Slack caps each at 3000 chars), then the images."""
    sections = []
    chunk = ""
    for line in str(text or "").split("\n"):
        while len(line) > SECTION_LIMIT:
            if chunk:
                sections.append(chunk)
                chunk = ""
            sections.append(line[:SECTION_LIMIT])
            line = line[SECTION_LIMIT:]
        candidate = f"{chunk}\n{line}" if chunk else line
        if len(candidate) > SECTION_LIMIT:
            sections.append(chunk)
            chunk = line
        else:
            chunk = candidate
    if chunk.strip():
        sections.append(chunk)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": value}}
              for value in sections if value.strip()]
    return (blocks[: MAX_BLOCKS - len(image_blocks)] + list(image_blocks))[:MAX_BLOCKS]


def strip_image_links(text, urls):
    """Drop ``![alt](url)`` (and bare ``url``) for images Slack now shows."""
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


def edit_kwargs(kwargs, row, channel):
    """Keep an edited message's image blocks: Slack would otherwise show the old words."""
    from integrations.models import CommunityBridgeDelivery

    from .public_echo import _command

    create = (
        CommunityBridgeDelivery.objects.filter(
            channel=channel, source_platform="buzz", target_platform="slack",
            delivery_type="create", source_message_id=row.source_message_id,
        ).order_by("-created_at").first()
    )
    command = _command(create.payload) if create is not None else None
    blocks = ((command or {}).get("wire") or {}).get("kwargs", {}).get("blocks") if isinstance(command, dict) else None
    images = [block for block in blocks or [] if isinstance(block, dict) and block.get("type") == "image"]
    if not images:
        return kwargs
    text = strip_image_links(kwargs.get("text", ""),
                             [match.group(1) for match in CHAT_IMAGE_LINK.finditer(str(kwargs.get("text") or ""))])
    return {**kwargs, "text": text or "Shared an image", "blocks": message_blocks(text, images)}


def _upload(row, client, filename, data):
    from .member_delivery import MemberDeliveryRetry

    ticket = client.voice_call(ALLOCATE, filename=filename, length=len(data))
    file_id, upload_url = ticket.get("file_id"), ticket.get("upload_url")
    if not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id) or not isinstance(upload_url, str):
        raise MemberDeliveryRetry("invalid_voice_upload_ticket")
    destination = urlsplit(upload_url)
    if (
        destination.netloc != "files.slack.com"
        or destination.scheme != "https"
        or not destination.path.startswith("/upload/")
        or destination.fragment
    ):
        raise MemberDeliveryRetry("invalid_voice_upload_destination")
    guard_delivery(row)
    try:
        with requests.post(
            upload_url,
            data=data,
            headers={"Content-Type": "application/octet-stream"},
            allow_redirects=False,
            stream=True,
            timeout=(4, 12),
        ) as response:
            if response.status_code != 200:
                raise MemberDeliveryRetry("voice_byte_upload_failed")
    except requests.RequestException:
        raise MemberDeliveryRetry("voice_byte_upload_failed") from None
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
    options = {
        "channel_id": wire["kwargs"]["channel"],
        "files": [{"id": wire["voice_file_id"], "title": "Voice message.wav"}],
    }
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
