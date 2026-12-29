"""media-intel's Wrapped show tools, over the same channel and token as the stat sheet.

One JSON-RPC ``tools/call`` per request to ``{MEDIA_INTEL_BASE_URL}/api/mcp``
with the integration's access token (``media_intel._config``). The tools and
their states are media-intel's ``specs/036-wrapped-show-job/spec.md``:
``find_person_by_photo`` gives a one-time upload address for the member's
photo, then ``start_wrapped_show``, ``get_wrapped_show``,
``confirm_wrapped_show`` and ``withdraw_wrapped_show``.

The camera path requires the Australian, single-use match contract documented
in docs/community-chat-wrapped.md. A legacy upload URL alone is insufficient.
Only a transient match result can be consumed by start_wrapped_show.

media-intel's links (the photo upload, sample faces, planned photos, the
finished video and poster) are fetched here and never handed to a client. The
token, the photo and every link stay out of logs and errors.
"""

from __future__ import annotations

import logging
import re
import tempfile
from urllib.parse import urlsplit

import requests
from django.conf import settings

from .media_intel import MCP_PATH, PROTOCOL_VERSION, _config, _message, _text

logger = logging.getLogger(__name__)

MAX_MESSAGE = 300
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


def configured():
    return all(_config())


def _origins():
    return [s.strip().rstrip("/") for s in settings.COMMUNITY_CHAT_WRAPPED_AU_ORIGINS.split(",")]


def approved_deployment():
    """Pin the reviewed deployment. A hostname alone is not evidence of residency."""
    api, workspace, _ = _config()
    origins = _origins()
    return bool(configured() and settings.COMMUNITY_CHAT_WRAPPED_AU_BUCKET
                and len(origins) in (2, 3)
                and all(re.fullmatch(r"https://[a-z0-9][a-z0-9.-]*(?::[0-9]+)?", o) for o in origins)
                and origins[:2] == [settings.DEFAULT_BACKEND_URL.rstrip("/"), api]
                and settings.COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE == workspace)


def _timeout():
    return float(getattr(settings, "MEDIA_INTEL_TIMEOUT_SECONDS", 20))


def call(tool, arguments):
    """The tool's structured answer, or ``ShowError``."""
    base_url, workspace_id, token = _config()
    if not (base_url and workspace_id and token):
        raise ShowError("not_connected", "media-intel isn't connected.", transient=True)
    # Switching off new requests must leave cleanup working. Once pinned,
    # never mistake a "not found" in a different workspace for deletion.
    if tool == "withdraw_wrapped_show":
        workspace = settings.COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE
        if ((workspace and workspace != workspace_id)
                or (settings.COMMUNITY_CHAT_WRAPPED_AU_ORIGINS and _origins()[1:2] != [base_url])):
            raise ShowError("cleanup_destination_changed", transient=True)
    elif not approved_deployment():
        raise ShowError("unapproved_deployment", transient=False)
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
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
    if not isinstance(body, dict):
        raise ShowError("unreadable", transient=True)
    if body.get("error"):
        error = body["error"]
        raise _refused(error.get("message") if isinstance(error, dict) else error)
    result = body.get("result")
    if not isinstance(result, dict):
        raise ShowError("unreadable", transient=True)
    if result.get("isError"):
        raise _refused(_text(result))
    content = result.get("structuredContent")
    if not isinstance(content, dict):
        raise ShowError("unreadable", transient=True)
    return content


def _refused(message):
    message = " ".join(str(message or "").split())[:MAX_MESSAGE] or "No reason given."
    return ShowError("refused", message, transient=False)


def _checked_link(url, *, upload=False):
    """Only use the reviewed matcher origin for uploads. Never follow a redirect."""
    try:
        parts = urlsplit(url if isinstance(url, str) else "")
    except ValueError:
        raise ShowError("unreadable", transient=True) from None
    allowed = _origins()[1:2] if upload else _origins()[1:]
    if (not approved_deployment() or f"{parts.scheme}://{parts.netloc}" not in allowed
            or parts.fragment or any(ord(c) < 32 or c == chr(92) for c in url)):
        raise ShowError("unapproved_destination", transient=False)
    return url


# ------------------------------------------------------------------ the tools

def send_photo(data, content_type):
    """Release one frame only to a matcher that explicitly supports immediate disposal."""
    opened = call("find_person_by_photo", {})
    query_id, upload_url = opened.get("query_id"), opened.get("upload_url")
    if (not isinstance(query_id, str) or not query_id or content_type != "image/jpeg"
            or opened.get("privacy") != "au-ephemeral-v1"):
        raise ShowError("private_match_unavailable", transient=False)
    try:
        response = requests.put(
            _checked_link(upload_url, upload=True), data=data, headers={"Content-Type": content_type},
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

    None left counts as withdrawn.
    """
    try:
        receipt = call("withdraw_wrapped_show", {"external_ref": str(external_ref)})
        count = receipt.get("withdrawn")
        if receipt.get("external_ref") != str(external_ref) or type(count) is not int or count < 0:
            raise ShowError("unconfirmed_withdrawal", transient=True)
    except ShowError as error:
        if not error.gone:
            raise


def download(url, *, max_bytes):
    """Fetch one 60-second link. Returns (a file positioned at its start, size, content type)."""
    try:
        response = requests.get(_checked_link(url), stream=True, timeout=_timeout(), allow_redirects=False)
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
