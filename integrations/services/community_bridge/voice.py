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

Every other attachment (video, documents, WebP, audio files) follows the voice
rules: a message with one such file uploads it as a native Slack file when the
poster may upload; otherwise each file becomes a signed backend link
(``bridge/slack-file/<token>``) that downloads or plays it.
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
FILE_META = "buzz_file_attachments"
FILE_TOKEN_SALT = "community-bridge-slack-file-v1"
# Slack hosts uploads up to this size; the adapter and backend read the whole
# file once to upload it.
MAX_FILE_BYTES = 100 * 1024 * 1024
# A signed link reads the file through the backend on every open, so only
# files up to this size get one. Bigger files are named and kept in MLAI Chat.
MAX_LINKED_FILE_BYTES = 25 * 1024 * 1024
MAX_FILES = 10
MIME = re.compile(r"[a-z]{1,64}/[a-z0-9.+-]{1,64}")
EXTENSION = re.compile(r"[a-z0-9]{1,10}")
# Types a browser may show inline from the signed link; anything else downloads.
INLINE_FILE_PREFIXES = ("video/", "audio/")
INLINE_FILE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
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


def _file_name(raw, mime, ext):
    """A short, Slack-safe file name from the Chat ``filename`` imeta part."""
    name = re.sub(r"[\x00-\x1f\x7f<>|*`\\/]+", " ", str(raw or "")).strip()
    name = re.sub(r"\s+", " ", name)[:120].strip(" .")
    if name:
        return name
    kind = mime.split("/", 1)[0]
    stem = {"video": "Video", "audio": "Audio", "image": "Image"}.get(kind, "File")
    return f"{stem}.{ext}"


def files_from_callback(event, raw):
    """Signed attachments that are neither the voice note nor a Slack image block.

    Video, documents, WebP and audio files, in message order (at most
    ``MAX_FILES``). Each must be a relay ``/media/<sha256>.<ext>`` URL that the
    signed message text names, exactly as for voice and images.
    """
    if not _signed_create(event, raw):
        return []
    text = str(event.get("text") or "")
    spoken = from_callback(event, raw)
    files = []
    seen = {spoken["sha256"]} if spoken else set()
    for parts in _imeta(raw):
        mime = parts.get("m", "")
        digest = parts.get("x", "")
        size = parts.get("size", "")
        url = parts.get("url", "")
        if mime in BLOCK_IMAGE_TYPES or digest in seen:
            continue
        try:
            path = urlsplit(url).path
        except ValueError:
            continue
        ext = path.rsplit(".", 1)[-1] if "." in path else ""
        if (
            DIGEST.fullmatch(digest)
            and re.fullmatch(r"[0-9]{1,9}", size)
            and 1 <= int(size) <= MAX_FILE_BYTES
            and MIME.fullmatch(mime)
            and EXTENSION.fullmatch(ext)
            and path == f"/media/{digest}.{ext}"
            and url in text
        ):
            seen.add(digest)
            files.append({
                "sha256": digest, "size": int(size), "url": url, "mime": mime, "ext": ext,
                "name": _file_name(parts.get("filename"), mime, ext),
            })
            if len(files) == MAX_FILES:
                break
    return files


def _valid_file(item):
    return (
        isinstance(item, dict)
        and isinstance(item.get("mime"), str)
        and MIME.fullmatch(item["mime"])
        and isinstance(item.get("ext"), str)
        and EXTENSION.fullmatch(item["ext"])
        and isinstance(item.get("sha256"), str)
        and DIGEST.fullmatch(item["sha256"])
        and type(item.get("size")) is int
        and 1 <= item["size"] <= MAX_FILE_BYTES
        and isinstance(item.get("url"), str)
        and isinstance(item.get("name"), str)
        and 0 < len(item["name"]) <= 120
    )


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
    wire = _prepare_files(row, channel, client, wire)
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


def _link_pattern(url):
    """``[label](url)``, ``![alt](<url>)``, ``<url|label>``, ``<url>`` or the bare URL."""
    quoted = re.escape(url)
    return re.compile(
        r"!?\[[^\]\n]*\]\(<?" + quoted + r">?\)|<" + quoted + r"(?:\|[^>\n]*)?>|" + quoted
    )


def _replace_link(text, url, replacement):
    """Put ``replacement`` where the Chat link was (or append it), dropping empty lines."""
    pattern = _link_pattern(url)
    lines = []
    found = False
    for line in str(text or "").split("\n"):
        if pattern.search(line):
            found = True
            line = pattern.sub(lambda _match: replacement, line).rstrip()
            if not line.strip():
                continue
        lines.append(line)
    if not found and replacement:
        lines.append(replacement)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _prepare_files(row, channel, client, wire):
    """Upload a lone file natively when the poster may; otherwise sign links."""
    files = ((row.payload or {}).get("metadata") or {}).get(FILE_META)
    if not isinstance(files, list):
        return wire
    files = [item for item in files[:MAX_FILES] if _valid_file(item)]
    if not files:
        return wire
    allowed = upload_channels()
    if (
        len(files) == 1
        and not wire.get("voice_file_id")
        and (allowed is None or channel.slack_channel_id in allowed)
        and _can_upload(client)
    ):
        from slack_sdk.errors import SlackApiError

        from .member_delivery import MemberDeliveryUnavailable

        try:
            return _upload_file(row, channel, client, wire, files[0])
        except SlackApiError as error:
            code = str((getattr(error, "response", None) or {}).get("error") or "")
            if code not in PERMANENT_UPLOAD_ERRORS:
                raise
        except MemberDeliveryUnavailable as error:
            if "voice_upload_scope_unavailable" not in str(error):
                raise
    return _link_files(row, channel, wire, files)


def _file_icon(mime):
    if mime.startswith("video/"):
        return ":film_frames:"
    if mime.startswith("audio/"):
        return ":musical_note:"
    if mime.startswith("image/"):
        return ":frame_with_picture:"
    return ":page_facing_up:"


def _file_replacement(row, channel, item):
    label = f"{_file_icon(item['mime'])} {item['name'].replace('&', '&amp;')}"
    if item["size"] <= MAX_LINKED_FILE_BYTES:
        return f"<{file_link(row, channel, item)}|{label}>"
    return f"{label} (open it in MLAI Chat)"


def _link_files(row, channel, wire, files):
    from .member_delivery import text_hash

    kwargs = dict(wire["kwargs"])
    text = kwargs.get("text", "")
    for item in files:
        text = _replace_link(text, item["url"], _file_replacement(row, channel, item))
    kwargs["text"] = text
    return {**wire, "kwargs": kwargs, "text_hash": text_hash(text)}


def private_media_from_callback(event, raw):
    """Voice, images and files on an owner device's signed private create."""
    media = {}
    spoken = from_callback(event, raw)
    if spoken:
        media["voice"] = spoken
    images = [image for image in images_from_callback(event, raw) if image["mime"] in BLOCK_IMAGE_TYPES]
    if images:
        media["images"] = images
    files = files_from_callback(event, raw)
    if files:
        media["files"] = files
    return media


def link_private_media(text, media, *, chat_channel_id, slack_workspace_id, slack_conversation_id,
                       event_id, author_id):
    """Swap Chat-only media links in a private message for signed links.

    The bridge bot is not in Slack DMs or private channels, so these links
    are what lets the other people in the conversation open the files. The
    adapter only exports a private room's file when its author is one of the
    owner devices that room's registration allows.
    """
    from types import SimpleNamespace

    if not isinstance(media, dict) or not media:
        return text
    row = SimpleNamespace(source_channel_id=chat_channel_id, source_message_id=event_id,
                          payload={"source_author_id": author_id})
    channel = SimpleNamespace(slack_workspace_id=slack_workspace_id, slack_channel_id=slack_conversation_id)
    spoken = media.get("voice")
    if _valid_voice(spoken):
        text = _replace_link(text, spoken["url"], f"<{voice_link(row, channel, spoken)}|{VOICE_LINK_LABEL}>")
    images = media.get("images")
    for image in images[:MAX_IMAGES] if isinstance(images, list) else []:
        if _valid_image(image) and image["mime"] in BLOCK_IMAGE_TYPES:
            text = _replace_link(text, image["url"], f"<{image_link(row, channel, image)}|:frame_with_picture: Image>")
    files = media.get("files")
    for item in files[:MAX_FILES] if isinstance(files, list) else []:
        if _valid_file(item):
            text = _replace_link(text, item["url"], _file_replacement(row, channel, item))
    return text


def _upload_file(row, channel, client, wire, item):
    from .member_delivery import MemberDeliveryRetry, text_hash

    guard_delivery(row)
    content = BuzzBridgeClient.read_file(
        channel_id=row.source_channel_id,
        slack_workspace_id=channel.slack_workspace_id,
        slack_channel_id=channel.slack_channel_id,
        event_id=row.source_message_id,
        author_id=(row.payload or {}).get("source_author_id"),
        sha256=item["sha256"], size=item["size"], mime=item["mime"], ext=item["ext"],
    )
    if len(content) != item["size"] or hashlib.sha256(content).hexdigest() != item["sha256"]:
        raise MemberDeliveryRetry("file_integrity_failed")
    file_id = _upload(row, client, item["name"], content)
    guard_delivery(row)
    kwargs = dict(wire["kwargs"])
    kwargs["text"] = _replace_link(kwargs.get("text", ""), item["url"], "")
    return {
        **wire, "kwargs": kwargs, "text_hash": text_hash(kwargs["text"]),
        "voice_file_id": file_id, "voice_file_title": item["name"],
    }


def file_link(row, channel, item):
    """A signed, unguessable backend URL for one file on one signed Chat message."""
    from django.core import signing

    token = signing.dumps(
        {
            "c": str(row.source_channel_id), "w": channel.slack_workspace_id,
            "sc": channel.slack_channel_id, "e": row.source_message_id,
            "a": (row.payload or {}).get("source_author_id"),
            "s": item["sha256"], "z": item["size"], "m": item["mime"], "x": item["ext"],
            "n": item["name"],
        },
        salt=FILE_TOKEN_SALT,
        compress=True,
    )
    base = str(getattr(settings, "DEFAULT_BACKEND_URL", "") or "").rstrip("/")
    return f"{base}/api/v1/integrations/bridge/slack-file/{token}"


def read_linked_file(token):
    """``(bytes, mime, name)`` for a token minted by ``file_link``; raises on any mismatch."""
    from django.core import signing

    data = signing.loads(token, salt=FILE_TOKEN_SALT)
    item = {"sha256": data.get("s"), "size": data.get("z"), "mime": data.get("m"),
            "ext": data.get("x"), "name": data.get("n"), "url": ""}
    if not _valid_file(item) or item["size"] > MAX_LINKED_FILE_BYTES:
        raise signing.BadSignature("unsupported file reference")
    content = BuzzBridgeClient.read_file(
        channel_id=data["c"], slack_workspace_id=data["w"], slack_channel_id=data["sc"],
        event_id=data["e"], author_id=data["a"], sha256=item["sha256"], size=item["size"],
        mime=item["mime"], ext=item["ext"],
    )
    if len(content) != item["size"] or hashlib.sha256(content).hexdigest() != item["sha256"]:
        raise BuzzBridgeError("MLAI Chat file did not match its message")
    return content, item["mime"], item["name"]


def shows_inline(mime):
    """Only plain media may render on the backend origin; the rest downloads."""
    return mime.startswith(INLINE_FILE_PREFIXES) or mime in INLINE_FILE_TYPES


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
    """Keep an edited message's files and image blocks as the create posted them.

    Slack would otherwise show the old words, or the Chat-only file links the
    create had replaced.
    """
    from integrations.models import CommunityBridgeDelivery

    from .public_echo import _command

    create = (
        CommunityBridgeDelivery.objects.filter(
            channel=channel, source_platform="buzz", target_platform="slack",
            delivery_type="create", source_message_id=row.source_message_id,
        ).order_by("-created_at").first()
    )
    command = _command(create.payload) if create is not None else None
    wire = (command or {}).get("wire") if isinstance(command, dict) else None
    wire = wire if isinstance(wire, dict) else {}
    files = (((create.payload or {}).get("metadata") or {}).get(FILE_META)
             if create is not None else None)
    if isinstance(files, list):
        text = kwargs.get("text", "")
        uploaded = wire.get("voice_file_title")
        for item in [item for item in files[:MAX_FILES] if _valid_file(item)]:
            if uploaded and len(files) == 1:
                replacement = ""
            else:
                replacement = _file_replacement(create, channel, item)
            if _link_pattern(item["url"]).search(text):
                text = _replace_link(text, item["url"], replacement)
        kwargs = {**kwargs, "text": text}
    blocks = wire.get("kwargs", {}).get("blocks") if isinstance(wire.get("kwargs"), dict) else None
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
        "files": [{"id": wire["voice_file_id"], "title": wire.get("voice_file_title") or "Voice message.wav"}],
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
