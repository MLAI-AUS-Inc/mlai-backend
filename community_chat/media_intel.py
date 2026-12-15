"""Send a Wrapped stat sheet to media-intel.

media-intel accepts personal access tokens (``mi_pat_…``) only on its MCP endpoint
(``POST /api/mcp``), not on the REST ``stat-sheets`` route, which needs a browser
session. So the sheet goes through the MCP tool ``upload_stat_sheet``: one stateless
JSON-RPC ``tools/call`` request. media-intel saves the sheet in one transaction, so a
refused upload saves nothing.

The token is a secret: it is sent only in the Authorization header and is never
logged or returned. Neither is the CSV.
"""

import json
import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

MCP_PATH = "/api/mcp"
TOOL = "upload_stat_sheet"
PROTOCOL_VERSION = "2025-06-18"
# upload_stat_sheet's csv maxLength.
MAX_CSV_CHARS = 1_048_576
MAX_MESSAGE = 300


class MediaIntelError(Exception):
    """An admin-facing reason the sheet wasn't sent, or may not have been."""

    def __init__(self, code, message, status):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def configured():
    return all(_config())


def _config():
    return (
        getattr(settings, "MEDIA_INTEL_BASE_URL", "").strip().rstrip("/"),
        getattr(settings, "MEDIA_INTEL_WORKSPACE_ID", "").strip(),
        getattr(settings, "MEDIA_INTEL_ACCESS_TOKEN", "").strip(),
    )


def not_connected():
    return MediaIntelError(
        "media_intel_not_connected",
        "media-intel isn't connected: set MEDIA_INTEL_BASE_URL, MEDIA_INTEL_WORKSPACE_ID and "
        "MEDIA_INTEL_ACCESS_TOKEN. The CSV export still works.",
        503,
    )


def _unavailable(detail, saved_unknown=False):
    after = (
        "The sheet may or may not have been saved: check media-intel's stat sheets before sending again."
        if saved_unknown else "Nothing was saved; try again later."
    )
    return MediaIntelError("media_intel_unavailable", f"media-intel couldn't be reached ({detail}). {after}", 502)


def _refused(message):
    message = " ".join(str(message or "").split())[:MAX_MESSAGE] or "No reason given."
    return MediaIntelError(
        "media_intel_refused", f"media-intel didn't accept the sheet: {message} Nothing was saved.", 502,
    )


def upload_stat_sheet(csv_text, name):
    """Upload the CSV as a stat sheet and return media-intel's match result."""
    base_url, workspace_id, token = _config()
    if not (base_url and workspace_id and token):
        raise not_connected()
    if len(csv_text) > MAX_CSV_CHARS:
        raise MediaIntelError(
            "media_intel_sheet_too_large",
            "The sheet is larger than media-intel accepts (1 MiB); narrow the scope. Nothing was sent.",
            400,
        )
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": TOOL,
            "arguments": {"workspace_id": workspace_id, "csv": csv_text, "name": name},
        },
    }
    try:
        response = requests.post(
            f"{base_url}{MCP_PATH}",
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": PROTOCOL_VERSION,
            },
            timeout=float(getattr(settings, "MEDIA_INTEL_TIMEOUT_SECONDS", 20)),
        )
    except requests.Timeout:
        logger.warning("media-intel stat sheet upload timed out")
        raise MediaIntelError(
            "media_intel_timeout",
            "media-intel didn't answer in time, so the sheet may or may not have been saved. "
            "Check media-intel's stat sheets before sending again.",
            504,
        ) from None
    except requests.ConnectionError as error:
        logger.warning("media-intel stat sheet upload failed: %s", type(error).__name__)
        raise _unavailable("connection failed") from None
    except requests.RequestException as error:
        logger.warning("media-intel stat sheet upload failed: %s", type(error).__name__)
        raise _unavailable("request failed", saved_unknown=True) from None

    if response.status_code in (401, 403):
        logger.warning("media-intel refused the access token: HTTP %s", response.status_code)
        raise MediaIntelError(
            "media_intel_unauthorised",
            "media-intel didn't accept MLAI's access token (invalid, expired or revoked). "
            "Nothing was saved; ask a media-intel workspace owner for a new token.",
            502,
        )
    if response.status_code != 200:
        logger.warning("media-intel stat sheet upload answered HTTP %s", response.status_code)
        raise _unavailable(f"HTTP {response.status_code}", saved_unknown=response.status_code >= 500)
    try:
        body = _message(response)
    except ValueError:
        raise _unavailable("unreadable answer", saved_unknown=True) from None
    if not isinstance(body, dict):
        raise _unavailable("unreadable answer", saved_unknown=True)
    if body.get("error"):
        error = body["error"]
        raise _refused(error.get("message") if isinstance(error, dict) else error)
    result = body.get("result")
    if not isinstance(result, dict):
        raise _unavailable("unreadable answer", saved_unknown=True)
    if result.get("isError"):
        raise _refused(_text(result))
    sheet = result.get("structuredContent")
    if not isinstance(sheet, dict):
        try:
            sheet = json.loads(_text(result))
        except (TypeError, ValueError):
            sheet = None
    if not isinstance(sheet, dict) or not sheet.get("sheet_id"):
        raise _unavailable("unreadable answer", saved_unknown=True)
    return dict(
        id=str(sheet["sheet_id"]),
        name=str(sheet.get("name") or name),
        rows=sheet.get("rows"),
        matched=_names(sheet.get("matched"), key="name"),
        unmatched=_names(sheet.get("unmatched")),
        ambiguous=_names(sheet.get("ambiguous")),
        without_name=list(sheet.get("without_name") or []),
        repeated=_names(sheet.get("repeated")),
    )


def _message(response):
    """The JSON-RPC answer, sent as JSON or as the last message of an event stream."""
    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if content_type != "text/event-stream":
        return response.json()
    events = [
        "\n".join(line[5:].removeprefix(" ") for line in event.splitlines() if line.startswith("data:"))
        for event in response.text.replace("\r\n", "\n").split("\n\n")
    ]
    events = [event for event in events if event]
    if not events:
        raise ValueError("no message in the event stream")
    return json.loads(events[-1])


def _text(result):
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            return item.get("text")
    return None


def _names(values, key=None):
    names = []
    for value in values or []:
        if key and isinstance(value, dict):
            value = value.get(key)
        if isinstance(value, str):
            names.append(value)
    return names
