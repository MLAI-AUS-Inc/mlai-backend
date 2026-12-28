"""media-intel's Wrapped show tools, over the same channel and token as the stat sheet.

One JSON-RPC ``tools/call`` per request to ``{MEDIA_INTEL_BASE_URL}/api/mcp``
with the integration's access token (``media_intel._config``). The tools and
their states are media-intel's ``specs/036-wrapped-show-job/spec.md``:
``find_person_by_photo`` gives a one-time upload address for the member's
photo, then ``start_wrapped_show``, ``get_wrapped_show``,
``confirm_wrapped_show`` and ``withdraw_wrapped_show``.

Parts of the contract sent from here need media-intel's matching change
before the rollout flag is turned on: ``start_wrapped_show`` takes
``photo_expires_at`` (the member's own deadline for their photo, RFC 3339),
and ``withdraw_wrapped_show`` takes ``external_ref`` in place of ``show_id`` to
withdraw every show started for one request. The full list is in
``docs/community-chat-wrapped.md``, "Before turning it on".

media-intel's links (the photo upload, sample faces, planned photos, the
finished video and poster) are fetched here and never handed to a client. The
token, the photo and every link stay out of logs and errors.
"""

from __future__ import annotations

import logging
import tempfile
from datetime import timezone
from urllib.parse import urlsplit

import requests
from django.conf import settings

from .media_intel import MCP_PATH, PROTOCOL_VERSION, _config, _message, _text

logger = logging.getLogger(__name__)

MAX_MESSAGE = 300
CHUNK = 1024 * 1024
# media-intel's answer when a show was withdrawn there or never existed.
GONE = "no such show"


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
        return self.code == "refused" and GONE in self.message.lower()


def configured():
    return all(_config())


def _timeout():
    return float(getattr(settings, "MEDIA_INTEL_TIMEOUT_SECONDS", 20))


def call(tool, arguments):
    """The tool's structured answer, or ``ShowError``."""
    base_url, workspace_id, token = _config()
    if not (base_url and workspace_id and token):
        raise ShowError("not_connected", "media-intel isn't connected.", transient=True)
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


def _checked_link(url):
    """A link media-intel gave: https, or on media-intel's own origin. Never followed through a redirect."""
    base = urlsplit(_config()[0])
    parts = urlsplit(url if isinstance(url, str) else "")
    same_origin = (parts.scheme, parts.netloc) == (base.scheme, base.netloc)
    if not parts.netloc or parts.username or parts.password or not (parts.scheme == "https" or same_origin):
        raise ShowError("unreadable", transient=True)
    return url


# ------------------------------------------------------------------ the tools

def send_photo(data, content_type):
    """Hand the member's photo over as a face query. Returns the ``query_id`` to start or continue a show with."""
    opened = call("find_person_by_photo", {})
    query_id, upload_url = opened.get("query_id"), opened.get("upload_url")
    if not isinstance(query_id, str) or not query_id:
        raise ShowError("unreadable", transient=True)
    try:
        response = requests.put(
            _checked_link(upload_url), data=data, headers={"Content-Type": content_type},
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
    return query_id


def _deadline(photo_expires_at):
    """RFC 3339 in UTC, to the second."""
    return photo_expires_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def start_show(query_id, *, display_name, external_ref, photo_consent, year, stats, badges, level_up,
               photo_expires_at=None):
    """Start a show. ``photo_expires_at`` is when media-intel must delete the photo: the member's own deadline."""
    arguments = {
        "query_id": query_id, "display_name": display_name, "external_ref": external_ref,
        "photo_consent": bool(photo_consent), "year": year, "stats": stats, "badges": badges,
    }
    if level_up:
        arguments["level_up"] = level_up
    if photo_expires_at is not None:
        arguments["photo_expires_at"] = _deadline(photo_expires_at)
    return call("start_wrapped_show", arguments)


def another_photo(show_id, query_id, *, photo_expires_at=None):
    """Give a show that waits for one another photo. Everything else stays as the show had it."""
    arguments = {"show_id": str(show_id), "query_id": query_id}
    if photo_expires_at is not None:
        arguments["photo_expires_at"] = _deadline(photo_expires_at)
    return call("start_wrapped_show", arguments)


def get_show(show_id):
    return call("get_wrapped_show", {"show_id": str(show_id)})


def confirm_show(show_id, **answers):
    return call("confirm_wrapped_show", {"show_id": str(show_id), **answers})


def withdraw_show(show_id):
    """Delete the show and everything it made in media-intel. A show already gone counts as withdrawn."""
    try:
        call("withdraw_wrapped_show", {"show_id": str(show_id)})
    except ShowError as error:
        if not error.gone:
            raise


def withdraw_shows_for(external_ref):
    """Withdraw every show started with ``external_ref``, also one whose start answer never reached us.

    None left counts as withdrawn.
    """
    try:
        call("withdraw_wrapped_show", {"external_ref": str(external_ref)})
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
