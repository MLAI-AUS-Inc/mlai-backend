"""What this app asks of Content Factory: a finished article, one part written again, or one new picture."""
from __future__ import annotations

import json
from typing import Any, Dict, Mapping, NamedTuple, Optional
from urllib.parse import quote

LARGEST_ANSWER = 6_000_000


class Answer(NamedTuple):
    """``status`` is 0 when nothing certain came back, so the same request may be sent again."""

    status: int
    body: Dict[str, Any]


def _call(method: str, path: str, body: Optional[Mapping] = None) -> Answer:
    import requests

    from content_factory.vibe_marketing_views import _content_factory_headers, _content_factory_remote_config
    from integrations.http_client import require_unlocked_remote_call

    require_unlocked_remote_call()
    config = _content_factory_remote_config()
    if not config.get("enabled"):
        return Answer(0, {})
    try:
        with requests.request(method, config["base_url"].rstrip("/") + path, json=body, headers=_content_factory_headers(),
                              timeout=(3, 15), stream=True, allow_redirects=False) as response:
            raw = response.raw.read(LARGEST_ANSWER + 1, decode_content=True)
            found = json.loads(raw) if raw and len(raw) <= LARGEST_ANSWER else {}
            return Answer(response.status_code, found if isinstance(found, dict) else {})
    except (requests.RequestException, OSError, ValueError):
        return Answer(0, {})


def finished_article(run_id: str, *, composition: bool = False, components: bool = False) -> Optional[Dict[str, Any]]:
    """What a run wrote: ``document`` in the form of document.py, and ``complete`` when nothing more will come of it.

    Empty when the run is over without a draft. None as long as that isn't certain."""
    suffix = "?composition=article-roles-2" if components else "?composition=article-roles-1" if composition else ""
    status, body = _call("GET", f"/api/runs/{quote(str(run_id), safe='')}/finished-article{suffix}")
    if status == 200 and isinstance(body.get("document"), dict):
        return body
    said = body.get("detail")
    return {} if status == 404 and isinstance(said, dict) and said.get("state") == "no_draft" else None


def stop(run_id: str, reason: str, by: str) -> bool:
    """Tell the writer that a run was stopped. True once it heard that, or has no such run to stop."""
    from content_factory.run_cancellation import cancellation_request_fields

    return _call("POST", f"/api/runs/{quote(str(run_id), safe='')}/cancel", cancellation_request_fields(reason, by)).status in (
        200, 202, 400, 404, 409)


def ask(request: Mapping) -> Answer:
    """Start a change. The same ``job`` starts it once, however often it is sent."""
    return _call("POST", "/api/article-changes", request)


def result(job: str) -> Answer:
    return _call("GET", f"/api/article-changes/{quote(job, safe='')}")
