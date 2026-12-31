"""media-intel's Wrapped show tools, using a dedicated or shared connection.

One JSON-RPC ``tools/call`` per request to the service's ``/api/mcp``.
The tools and their states are media-intel's ``specs/036-wrapped-show-job/spec.md``:
``find_person_by_photo`` gives a one-time upload address for the member's
photo, then ``start_wrapped_show``, ``get_wrapped_show``,
``confirm_wrapped_show`` and ``withdraw_wrapped_show``.

The camera path requires the Australian, single-use match contract documented
in docs/community-chat-wrapped.md. A legacy upload URL alone is insufficient.
Only a transient match result can be consumed by start_wrapped_show.

media-intel's links (the photo upload, sample faces and planned photos) are
fetched here and never handed to a client. The one exception is a finished
show's video and poster, which stay in media-intel: a member is sent to a fresh
link for them on demand (``wrapped_media_intel.media_link``), never to a stored
one. The token, the photo and every link stay out of logs and errors.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import secrets
import tempfile
from urllib.parse import urlsplit

import requests
from django.conf import settings
from PIL import Image

from .media_intel import MCP_PATH, PROTOCOL_VERSION, _message, _text
from .media_intel import _config as _shared_config

logger = logging.getLogger(__name__)

MAX_MESSAGE = 300
# Calls that remove what media-intel made: they keep retrying while the pinned deployment is unapproved.
CLEANUP_TOOLS = {"withdraw_wrapped_show", "delete_wrapped"}
CHUNK = 1024 * 1024
# media-intel's answer when a show was withdrawn there or never existed.
GONE = {"no such show", "no such show in this workspace"}


class ShowError(Exception):
    """Why a show call did not succeed.

    ``transient`` is true when nothing can be concluded about the request: the
    service was unreachable, slow or answered unreadably, or refused the token.
    Otherwise media-intel read the call and refused it, with ``message``.
    """

    def __init__(self, code, message="", *, transient):
        super().__init__(code)
        self.code, self.message, self.transient = code, message, transient

    @property
    def gone(self):
        return self.code == "refused" and self.message.lower().rstrip(".") in GONE


def _dedicated_config():
    return (
        settings.COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_BASE_URL,
        settings.COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_WORKSPACE_ID,
        settings.COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ACCESS_TOKEN,
    )


def _config():
    dedicated = _dedicated_config()
    return dedicated if any(dedicated) else _shared_config()


def uses_dedicated_connection():
    """Whether show calls must stay separate from the admin stats connection."""
    return any(_dedicated_config())


def configured():
    return all(_config())


def _origins():
    return [s.strip().rstrip("/") for s in settings.COMMUNITY_CHAT_WRAPPED_AU_ORIGINS.split(",")]


def destination():
    """Identify the original service and workspace across credential rotations."""
    api, workspace, _ = _config()
    return hashlib.sha256(json.dumps([api, workspace]).encode()).hexdigest()


def approved_matcher():
    """Verify the service pins independently of the rollout.

    Every show call needs only this: a finished show's files stay in media-intel, so no bucket is involved.
    """
    api, workspace, _ = _config()
    origins = _origins()
    return bool(configured()
                and len(origins) in (2, 3)
                and all(re.fullmatch(r"https://[a-z0-9][a-z0-9.-]*(?::[0-9]+)?", o) for o in origins)
                and origins[:2] == [settings.DEFAULT_BACKEND_URL.rstrip("/"), api]
                and settings.COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE == workspace)


def file_origins():
    """Where a finished show's files are served from, for the share page's content policy."""
    return _origins()[1:] if approved_matcher() else []


def _timeout():
    return float(getattr(settings, "MEDIA_INTEL_TIMEOUT_SECONDS", 20))


def call(tool, arguments):
    """The tool's structured answer, or ``ShowError``."""
    base_url, workspace_id, token = _config()
    if not (base_url and workspace_id and token):
        raise ShowError("not_connected", "media-intel isn't connected.", transient=True)
    # Switching off new requests must leave cleanup working. Once pinned,
    # never mistake a "not found" in a different workspace for deletion.
    if not approved_matcher():
        if tool in CLEANUP_TOOLS:
            raise ShowError("cleanup_destination_changed", transient=True)
        raise ShowError("unapproved_deployment", transient=False)
    payload = {
        # Correlate the first start response before we have a show ID.
        "jsonrpc": "2.0", "id": secrets.randbits(52), "method": "tools/call",
        "params": {"name": tool, "arguments": {"workspace_id": workspace_id, **arguments}},
    }
    try:
        response = requests.post(
            f"{base_url}{MCP_PATH}", json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": PROTOCOL_VERSION,
            },
            timeout=_timeout(), allow_redirects=False,
        )
    except requests.RequestException as error:
        logger.warning("media-intel %s failed: %s", tool, type(error).__name__)
        raise ShowError("unavailable", transient=True) from None
    if response.status_code in (401, 403):
        logger.warning("media-intel refused the access token for %s: HTTP %s", tool, response.status_code)
        raise ShowError("unauthorised", transient=True)
    if response.status_code != 200:
        logger.warning("media-intel %s answered HTTP %s", tool, response.status_code)
        raise ShowError("unavailable", transient=True)
    try:
        body = _message(response)
    except ValueError:
        raise ShowError("unreadable", transient=True) from None
    if (not isinstance(body, dict) or body.get("jsonrpc") != "2.0"
            or type(body.get("id")) is not int or body["id"] != payload["id"]):
        raise ShowError("unreadable", transient=True)
    if body.get("error"):
        error = body["error"]
        raise _refused(error.get("message") if isinstance(error, dict) else error)
    result = body.get("result")
    if not isinstance(result, dict):
        raise ShowError("unreadable", transient=True)
    if result.get("isError"):
        raise _refused(_text(result) if isinstance(result.get("content"), list) else None)
    content = result.get("structuredContent")
    # The stat-sheet endpoint also supports MCP clients returning JSON as text.
    # Do not let a text block override a malformed structured response.
    if "structuredContent" not in result and isinstance(result.get("content"), list):
        try:
            content = json.loads(_text(result))
        except (TypeError, ValueError):
            raise ShowError("unreadable", transient=True) from None
    if not isinstance(content, dict):
        raise ShowError("unreadable", transient=True)
    return content


def _refused(message):
    message = " ".join(str(message or "").split())[:MAX_MESSAGE] or "No reason given."
    return ShowError("refused", message, transient=False)


def checked_link(url, *, upload=False):
    """Only use the reviewed matcher origin for uploads, and the pinned origins for files. Never follow a redirect."""
    try:
        parts = urlsplit(url if isinstance(url, str) else "")
    except ValueError:
        raise ShowError("unreadable", transient=True) from None
    allowed = _origins()[1:2] if upload else _origins()[1:]
    if (not approved_matcher() or f"{parts.scheme}://{parts.netloc}" not in allowed
            or parts.fragment or any(ord(c) < 32 or c == chr(92) for c in url)):
        raise ShowError("unapproved_destination", transient=False)
    return url


# ------------------------------------------------------------------ the tools

def _open_query():
    """Validate the grant before sending any bytes to the matcher."""
    opened = call("find_person_by_photo", {})
    query_id = opened.get("query_id")
    if (not isinstance(query_id, str) or not query_id.strip()
            or opened.get("privacy") != "au-ephemeral-v1"):
        raise ShowError("private_match_unavailable", transient=False)
    accepts = opened.get("accepts", ["image/jpeg"])
    limit = opened.get("max_bytes")
    if (not isinstance(accepts, list) or "image/jpeg" not in accepts
            or (limit is not None and (type(limit) is not int or limit < 1))):
        raise ShowError("incompatible_upload", transient=False)
    return query_id, checked_link(opened.get("upload_url"), upload=True), limit


def send_photo(data, content_type):
    """Release one frame only to a matcher that explicitly supports immediate disposal."""
    if not approved_matcher():
        raise ShowError("unapproved_deployment", transient=False)
    if content_type != "image/jpeg" or not data:
        raise ShowError("incompatible_upload", transient=False)
    return _send_jpeg(data)


def probe_disposal():
    """Test a pinned matcher before the rollout, with no user-provided inputs."""
    data = io.BytesIO()
    Image.new("RGB", (320, 240), "#808080").save(data, format="JPEG")
    _send_jpeg(data.getvalue())


def _send_jpeg(data):
    query_id, upload_url, limit = _open_query()
    if limit is not None and len(data) > limit:
        raise ShowError("incompatible_upload", transient=False)
    try:
        response = requests.put(
            upload_url, data=data, headers={"Content-Type": "image/jpeg"},
            timeout=_timeout(), allow_redirects=False,
        )
    except requests.RequestException as error:
        logger.warning("media-intel photo upload failed: %s", type(error).__name__)
        raise ShowError("unavailable", transient=True) from None
    if response.status_code in (400, 409):
        raise ShowError("refused", "media-intel didn't take the photo.", transient=False)
    if response.status_code != 200:
        logger.warning("media-intel photo upload answered HTTP %s", response.status_code)
        raise ShowError("unavailable", transient=True)
    try:
        receipt = response.json()
    except ValueError:
        raise ShowError("missing_disposal_receipt", transient=False) from None
    if (not isinstance(receipt, dict) or receipt.get("query_id") != query_id
            or receipt.get("camera_data_discarded") is not True):
        raise ShowError("missing_disposal_receipt", transient=False)
    return query_id


def start_show(query_id, *, display_name, external_ref, photo_consent, year, stats, badges, level_up):
    """Use a disposable match reference and stock artwork only."""
    if photo_consent is not False:
        raise ShowError("invalid_consent", transient=False)
    arguments = {
        "query_id": query_id, "display_name": display_name, "external_ref": external_ref,
        "photo_consent": False, "year": year, "stats": stats, "badges": badges,
    }
    if level_up:
        arguments["level_up"] = level_up
    return call("start_wrapped_show", arguments)


def another_photo(show_id, query_id):
    """Retry a match with a new disposable reference."""
    return call("start_wrapped_show", {"show_id": str(show_id), "query_id": query_id})


def get_show(show_id):
    return call("get_wrapped_show", {"show_id": str(show_id)})


def confirm_show(show_id, **answers):
    return call("confirm_wrapped_show", {"show_id": str(show_id), **answers})


def withdraw_show(show_id):
    """Delete the show and everything it made in media-intel. A show already gone counts as withdrawn."""
    try:
        receipt = call("withdraw_wrapped_show", {"show_id": str(show_id)})
        if receipt.get("show_id") != str(show_id) or receipt.get("withdrawn") is not True:
            raise ShowError("unconfirmed_withdrawal", transient=True)
    except ShowError as error:
        if not error.gone:
            raise


def withdraw_shows_for(external_ref):
    """Withdraw every show started with ``external_ref``, also one whose start answer never reached us.

    None left counts as withdrawn. media-intel answers ``withdrawn`` (whether any went) and ``withdrawn_count``.
    """
    try:
        receipt = call("withdraw_wrapped_show", {"external_ref": str(external_ref)})
        count = receipt.get("withdrawn_count", receipt.get("withdrawn"))
        if receipt.get("external_ref") != str(external_ref) or type(count) is not int or count < 0:
            raise ShowError("unconfirmed_withdrawal", transient=True)
    except ShowError as error:
        if not error.gone:
            raise


# A ranged answer's "bytes 0-<last>/<total>".
RANGE_TOTAL = re.compile(r"bytes 0-(\d+)/(\d+)")


def peek(url, length):
    """The first ``length`` bytes behind one 60-second link and the served file's total size, reading no more.

    The size is the total a ranged (206) answer gives in ``Content-Range``, or a whole (200) answer's
    ``Content-Length`` when the server ignores the range; None when the answer doesn't say, or says it for an
    encoded body. Returns ``(head, size)``.
    """
    try:
        response = requests.get(
            checked_link(url), headers={"Range": f"bytes=0-{length - 1}", "Accept-Encoding": "identity"},
            stream=True, timeout=_timeout(), allow_redirects=False)
    except requests.RequestException as error:
        logger.warning("media-intel file read failed: %s", type(error).__name__)
        raise ShowError("unavailable", transient=True) from None
    with response:
        if response.status_code not in (200, 206):
            logger.warning("media-intel file read answered HTTP %s", response.status_code)
            raise ShowError("unavailable", transient=True)
        size = _served_size(response)
        data = b""
        try:
            for chunk in response.iter_content(length):
                data += chunk
                if len(data) >= length:
                    break
        except requests.RequestException:
            raise ShowError("unavailable", transient=True) from None
    return data[:length], size


def _served_size(response):
    headers = response.headers
    if (headers.get("Content-Encoding") or "identity").strip().lower() != "identity":
        return None
    if response.status_code == 206:
        found = RANGE_TOTAL.fullmatch((headers.get("Content-Range") or "").strip())
        return int(found.group(2)) if found else None
    length = (headers.get("Content-Length") or "").strip()
    return int(length) if length.isdigit() else None


def download(url, *, max_bytes):
    """Fetch one 60-second link. Returns (a file positioned at its start, size, content type)."""
    try:
        response = requests.get(checked_link(url), stream=True, timeout=_timeout(), allow_redirects=False)
    except requests.RequestException as error:
        logger.warning("media-intel file download failed: %s", type(error).__name__)
        raise ShowError("unavailable", transient=True) from None
    with response:
        if response.status_code != 200:
            logger.warning("media-intel file download answered HTTP %s", response.status_code)
            raise ShowError("unavailable", transient=True)
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise ShowError("too_large", transient=False)
        out = tempfile.SpooledTemporaryFile(max_size=8 * CHUNK)
        size = 0
        try:
            for chunk in response.iter_content(CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise ShowError("too_large", transient=False)
                out.write(chunk)
        except requests.RequestException:
            out.close()
            raise ShowError("unavailable", transient=True) from None
        except ShowError:
            out.close()
            raise
        content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    out.seek(0)
    return out, size, content_type
