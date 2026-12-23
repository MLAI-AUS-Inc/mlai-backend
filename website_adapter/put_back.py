"""A founder undoes a removal of ours on GitHub: with the button on its pull request, with ``git revert``, or by setting their
branch back to the commit before it.

Then our articles are on their website again, and nobody pressed anything here. GitHub tells which pull request or which commit
was undone. So the removal counts as taken back: the articles are live on every screen, and each way out is open again.
A job that still waited for the pages to be gone from the live website ends, because they stay.

Only a removal is looked for. An article that somebody undoes on GitHub stays on our list until it is taken off here, because
what may be on a website counts as there.
"""
from __future__ import annotations

from functools import partial
import logging
import re
from typing import Any, Mapping, Set, Tuple

from django.db import transaction
from django.utils import timezone

from . import older, queue, registry
from .models import WebsiteChange, WebsiteJob

logger = logging.getLogger(__name__)

_PULL_REQUEST = re.compile(r"(?m)^Reverts (?:[\w.-]+/[\w.-]+)?#(\d{1,9})\b")            # What GitHub's button writes into the new one.
_COMMIT = re.compile(r"\bThis reverts commit ([0-9a-f]{40})\b")                          # And what Git writes itself.


def heard_from_github(event_type: str, payload: Any) -> int:
    """How many removals of ours this event undid."""
    branch, undone = _undone(event_type, payload if isinstance(payload, dict) else {})
    if not branch or not undone:
        return 0                                    # GitHub tells us of everything, and hardly any of it is this.
    there = WebsiteChange.objects.filter(kind=WebsiteChange.REMOVAL, state=WebsiteChange.LIVE, connection__branch=branch,
                                         connection__repository_id=payload["repository"]["id"]).only("connection_id", "landed")
    found = [row for row in there if undone & {f"#{row.landed.get('pull_request')}", str(row.landed.get("commit")), f"back to {row.landed.get('parent')}"}]
    return sum(_take_back(row.connection_id, row.pk) for row in found)


@transaction.atomic
def _take_back(connection_id, removal_id) -> int:
    """The articles page that waited for their next article is there again, too."""
    queue.lock(connection_id)
    removal = WebsiteChange.objects.select_for_update().defer("contents", "checked").get(pk=removal_id)
    if removal.state != WebsiteChange.LIVE:
        return 0
    rows, now = WebsiteChange.objects.filter(connection_id=connection_id), timezone.now()
    rows.filter(pk=removal_id).update(state=WebsiteChange.TAKEN_BACK, updated_at=now)
    back = list(rows.filter(pk__in=removal.takes_out).only("kind", "article_id", "imported"))
    if any(row.kind == WebsiteChange.SETUP for row in back):
        rows.filter(kind=WebsiteChange.SETUP, state=WebsiteChange.WAITING).update(state=WebsiteChange.DROPPED, updated_at=now)
    older.put_back(connection_id, {row.article_id for row in back if row.imported and row.article_id})
    for job in WebsiteJob.objects.filter(connection_id=connection_id, saved__leaving__removal=str(removal_id)).exclude(state__in=queue.ENDED).only("pk"):
        queue.stop(job, result={"undone_on_github": True})
    transaction.on_commit(partial(registry.follow, connection_id))
    logger.info("website_removal_undone_on_github connection=%s change=%s", connection_id, removal_id)
    return 1


def _undone(event_type: str, payload: Mapping[str, Any]) -> Tuple[str, Set[str]]:
    """The branch it happened in, the pull requests and commits that it undid, and the commit that the branch was set back to."""
    repository, pull, back = payload.get("repository"), payload.get("pull_request"), set()
    if not isinstance(repository, dict) or type(repository.get("id")) is not int:
        return "", set()
    if event_type == "pull_request" and isinstance(pull, dict) and payload.get("action") == "closed" and pull.get("merged") is True:
        base = pull.get("base")
        said, branch = [pull.get("body")], base.get("ref") if isinstance(base, dict) else ""
    elif event_type == "push" and isinstance(payload.get("commits"), list):
        said, branch = [each.get("message") for each in payload["commits"] if isinstance(each, dict)], str(payload.get("ref") or "").removeprefix("refs/heads/")
        back = {f"back to {payload.get('after')}"}
    else:
        return "", set()
    words = [each for each in said if isinstance(each, str)]
    pulls = {f"#{number}" for each in words for number in _PULL_REQUEST.findall(each)}
    return str(branch or ""), back | pulls | {commit for each in words for commit in _COMMIT.findall(each)}
