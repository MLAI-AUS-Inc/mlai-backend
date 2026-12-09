"""Owner-authenticated file reads from the Matrix server hosting a verified Dot room."""

import re
from urllib.parse import quote

import requests
from django.conf import settings
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from rest_framework.exceptions import NotFound
from urllib3.exceptions import HTTPError

from . import dot_matrix as matrix

MAX_BYTES = 20 * 1024 * 1024
MXC = re.compile(r"mxc://([A-Za-z0-9.:-]{1,255})/([A-Za-z0-9_-]{1,255})")
PASSIVE = {
    "m.image": {"image/png", "image/jpeg", "image/gif", "image/webp"},
    "m.video": {"video/mp4", "video/webm"},
    "m.audio": {"audio/mpeg", "audio/mp4", "audio/ogg", "audio/wav", "audio/webm"},
}
OCTETS = "application/octet-stream"


def local_media(binding, content):
    url = content.get("url")
    match = MXC.fullmatch(url) if isinstance(url, str) else None
    if not match or match[1] != binding.dot.partition(":")[2] or "file" in content:
        return None
    return match.groups()


def describe_asset(binding, content):
    if not local_media(binding, content) or content.get("msgtype") not in (*PASSIVE, "m.file"):
        return None
    info = content.get("info")
    info = info if isinstance(info, dict) else {}
    size = info.get("size")
    if type(size) is int and (size < 0 or size > MAX_BYTES):
        return None
    filename = content.get("filename") or content.get("body") or "Attachment"
    if not isinstance(filename, str):
        filename = "Attachment"
    name = "".join(c for c in filename.replace("\\", "/").rsplit("/", 1)[-1] if c.isprintable())[:240].strip()
    name = name if name not in ("", ".", "..") else "Attachment"
    mime = info.get("mimetype")
    mime = mime.lower() if isinstance(mime, str) and re.fullmatch(r"[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+", mime) else OCTETS
    msgtype = content["msgtype"]
    kind = mime.partition("/")[0] if mime in PASSIVE.get(msgtype, ()) else "file"
    result = {"name": name, "mime_type": mime, "media_type": kind}
    if type(size) is int:
        result["size"] = size
    return result


def _verified_mime(expected, data):
    # Only passive formats with a matching container signature can render inline.
    if expected == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return expected
    if expected == "image/jpeg" and data.startswith(b"\xff\xd8\xff"):
        return expected
    if expected == "image/gif" and data[:6] in (b"GIF87a", b"GIF89a"):
        return expected
    if expected in ("image/webp", "audio/wav") and data[:4] == b"RIFF":
        return expected if data[8:12] == ("WEBP" if expected == "image/webp" else "WAVE").encode() else OCTETS
    if expected in ("video/mp4", "audio/mp4") and data[4:8] == b"ftyp":
        return expected
    if expected in ("video/webm", "audio/webm") and data.startswith(b"\x1a\x45\xdf\xa3"):
        return expected
    if expected == "audio/ogg" and data.startswith(b"OggS"):
        return expected
    if expected == "audio/mpeg" and (data.startswith(b"ID3") or len(data) >= 2 and data[0] == 255 and data[1] & 224 == 224):
        return expected
    return OCTETS


def _download(binding, media):
    server, identifier = media
    path = f"/_matrix/client/v1/media/download/{quote(server, safe='')}/{quote(identifier, safe='')}"
    params = {"allow_redirect": "false", "allow_remote": "false"}
    if binding.act_as:
        params["user_id"] = binding.act_as
    try:
        with requests.get(binding.origin + path, params=params, headers={"Authorization": "Bearer " + binding.token},
                          verify=settings.AGENT_RUNTIME_DOT_MATRIX_CA_FILE or True, allow_redirects=False,
                          timeout=(3, 30), stream=True) as response:
            if response.status_code in (403, 404, 410):
                raise NotFound("This attachment is unavailable.")
            if response.status_code != 200:
                raise matrix.BridgeUnavailable()
            data = response.raw.read(MAX_BYTES + 1, decode_content=True)
    except (requests.RequestException, HTTPError, OSError):
        raise matrix.BridgeUnavailable() from None
    if len(data) > MAX_BYTES:
        raise NotFound("This attachment exceeds the bridge size limit.")
    return data


def _byte_range(header, size):
    match = re.fullmatch(r"bytes=(\d{0,12})-(\d{0,12})", header)
    if not match or not any(match.groups()) or size == 0:
        return None
    first, last = match.groups()
    if not first:
        return (max(0, size - int(last)), size - 1) if int(last) else None
    start, end = int(first), min(size - 1, int(last)) if last else size - 1
    return (start, end) if start <= end else None


def serve(binding, event_id, range_header=None):
    from .dot_timeline import _applied_content
    if not isinstance(event_id, str) or not matrix.EVENT_ID.fullmatch(event_id):
        raise NotFound()
    root = binding.room_request("GET", f"event/{quote(event_id, safe='')}")
    if not binding.accepts(root) or root["event_id"] != event_id or root["type"] != "m.room.message":
        raise NotFound()
    relation = root["content"].get("m.relates_to")
    if isinstance(relation, dict) and relation.get("rel_type") == "m.replace":
        raise NotFound()
    if isinstance(root.get("unsigned"), dict) and root["unsigned"].get("redacted_because"):
        raise NotFound()
    content = _applied_content(binding, root, {})
    asset = describe_asset(binding, content)
    if not asset:
        raise NotFound("This attachment is unavailable.")
    data = _download(binding, local_media(binding, content))
    if "size" in asset and asset["size"] != len(data):
        raise matrix.BridgeUnavailable("The attachment size could not be verified.")
    mime = _verified_mime(asset["mime_type"], data) if asset["media_type"] != "file" else OCTETS
    size = len(data)
    if range_header:
        span = _byte_range(range_header, size)
        if span is None:
            response = HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})
        else:
            start, end = span
            response = HttpResponse(data[start:end + 1], content_type=mime, status=206,
                                    headers={"Content-Range": f"bytes {start}-{end}/{size}"})
    else:
        response = HttpResponse(data, content_type=mime)
    response["Content-Length"] = str(len(response.content))
    response["Accept-Ranges"] = "bytes"
    response["Content-Disposition"] = content_disposition_header(mime == OCTETS, asset["name"])
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response
