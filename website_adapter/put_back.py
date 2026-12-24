"""A founder undoes something of ours in their own code, and every screen knows it.

GitHub has a button for it on each pull request, and Git has ``git revert``. A branch can be set back to an older commit. Lovable
goes back to an earlier version with a commit that names that version, and anybody can delete a file. Nobody presses anything here,
so GitHub's events are read for two things:

- Which removal of ours was undone, as far as the event tells: by what it says, by the commit that their branch was set back to, or
  by the files that are there again. That removal counts as taken back at once, and each way out is open again. A job that still
  waited for the pages to be gone from the live website ends, because they stay. They are live once a visitor finds them again
  (``publishing.wait_for_visitors``). After the founder has left it is all that we go by, because then nobody here opens their code
  any more.
- Whether somebody else touched a file of ours. What that means only the code can tell, so a worker looks whether the list of
  changes is still true. It costs nothing, and an article that is gone from their code isn't called live any longer.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import partial
import logging
import re
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Set

from django.db import transaction
from django.utils import timezone

from content_factory.website_models import WebsiteConnection

from . import older, publishing, queue, registry
from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob

logger = logging.getLogger(__name__)

_PULL_REQUEST = re.compile(r"(?m)^Reverts (?:[\w.-]+/[\w.-]+)?#(\d{1,9})\b")            # What GitHub's button writes into the new one.
_COMMIT = re.compile(r"\bThis reverts commit ([0-9a-f]{40})\b")                          # And what Git writes itself.
_BY_US = re.compile(r"(?m)^(?:MLAI-Change: |(?:Made|Published) with MLAI Chat\.$)")      # In every commit that a worker makes.
_NOBODY_LOOKS = (WebsiteConnection.State.DISCONNECTED, WebsiteConnection.State.REVOKED)


@dataclass(frozen=True)
class _Happened:
    """What an event says about one branch."""

    repository: int
    branch: str
    undone: FrozenSet[str]                          # Pull requests and commits, and the commit that the branch was set back to.
    there_again: FrozenSet[str] = frozenset()       # Files that others added.
    touched: FrozenSet[str] = frozenset()           # Files that others added, changed or deleted.
    forced: bool = False                            # Whatever was there before may be gone.
    commit: str = ""

    def undid(self, removal: WebsiteChange) -> bool:
        landed, deleted = removal.landed, {each["path"] for each in _files(removal) if each.get("before") and not each.get("after")}
        return bool(self.undone & {f"#{landed.get('pull_request')}", str(landed.get("commit")), f"back to {landed.get('parent')}"}
                    or len(deleted) > 1 and deleted <= self.there_again)        # One file alone may be a page of their own.

    def may_change(self, rows: Iterable[WebsiteChange]) -> bool:
        """Whether some of these may not be as we left them any more."""
        return self.forced or any(not self.touched.isdisjoint(_ours(row)) for row in rows)


def heard_from_github(event_type: str, payload: Any) -> int:
    """How many removals of ours this event undid."""
    happened = _read(event_type, payload if isinstance(payload, dict) else {})
    if happened is None:
        return 0                                    # GitHub tells us of everything, and hardly any of it is about us.
    websites: Dict[Any, List[WebsiteChange]] = defaultdict(list)
    for row in WebsiteChange.objects.filter(connection__repository_id=happened.repository, connection__branch=happened.branch,
                                            state__in=(WebsiteChange.LIVE, WebsiteChange.TAKEN_BACK)).defer("contents", "checked"):
        websites[row.connection_id].append(row)
    undone = 0
    for connection_id, rows in websites.items():
        undone += sum(_take_back(connection_id, row.pk) for row in rows
                      if row.kind == WebsiteChange.REMOVAL and row.state == WebsiteChange.LIVE and happened.undid(row))
        if happened.may_change(rows):
            _look(connection_id, happened.commit)
    return undone


def _look(connection_id, commit: str) -> None:
    """Have a worker see what of ours is in their code now. A look that waits, for its turn or because it failed, sees this too."""
    website = _looked_after(connection_id)
    if website is None:
        return
    waits = next((job for job in queue.unfinished(website) if queue.LOOK in job.about and job.state != WebsiteJob.WORKING), None)
    try:
        if waits:
            queue.again(waits)
        else:
            queue.ask(website, WebsiteJob.CHECK, about=[queue.LOOK, commit], request={"look": True})
    except queue.Leaving:
        pass                    # Taking everything out begins with the same look.


def _looked_after(connection_id) -> Optional[WebsiteConnection]:
    """The website, as long as a worker may look at it."""
    return WebsiteConnection.objects.filter(pk=connection_id, website_setup__isnull=False).exclude(state__in=_NOBODY_LOOKS).first()


@transaction.atomic
def _take_back(connection_id, removal_id) -> int:
    """The articles page that waited for their next article is there again, too."""
    queue.lock(connection_id)
    removal = WebsiteChange.objects.select_for_update().defer("contents", "checked").get(pk=removal_id)
    if removal.state != WebsiteChange.LIVE:
        return 0
    rows, now = WebsiteChange.objects.filter(connection_id=connection_id), timezone.now()
    rows.filter(pk=removal_id).update(state=WebsiteChange.TAKEN_BACK, updated_at=now)
    back = list(rows.filter(pk__in=removal.takes_out).defer("contents", "checked"))
    if any(row.kind == WebsiteChange.SETUP for row in back):
        rows.filter(kind=WebsiteChange.SETUP, state=WebsiteChange.WAITING).update(state=WebsiteChange.DROPPED, updated_at=now)
    if _looked_after(connection_id):
        for row in {row.article_id: row for row in what_is_on(back) if not row.imported}.values():      # Of an article the last edit.
            rows.filter(pk=row.pk).update(landed={**row.landed, "seen_live_at": ""}, updated_at=now)
        transaction.on_commit(partial(publishing.wait_for_visitors, connection_id))
    older.put_back(connection_id, {row.article_id for row in back if row.imported and row.article_id})
    for job in WebsiteJob.objects.filter(connection_id=connection_id, saved__leaving__removal=str(removal_id)).exclude(state__in=queue.ENDED).only("pk"):
        queue.stop(job, result={"undone_on_github": True})
    transaction.on_commit(partial(registry.follow, connection_id))
    logger.info("website_removal_undone_on_github connection=%s change=%s", connection_id, removal_id)
    return 1


# --- what GitHub sends ---------------------------------------------------------------------------------------------

def _read(event_type: str, payload: Mapping[str, Any]) -> Optional[_Happened]:
    """None for everything that changes no code."""
    repository, pull = payload.get("repository"), payload.get("pull_request")
    if not isinstance(repository, dict) or type(repository.get("id")) is not int:
        return None
    if event_type == "pull_request" and isinstance(pull, dict) and payload.get("action") == "closed" and pull.get("merged") is True:
        base = pull.get("base")
        branch, undone = str(base.get("ref") or "") if isinstance(base, dict) else "", _undone([pull.get("body")])
        return _Happened(repository["id"], branch, undone) if branch and undone else None
    if event_type != "push" or not isinstance(payload.get("commits"), list):
        return None
    commits, after = [each for each in payload["commits"] if isinstance(each, dict)], str(payload.get("after") or "")
    others = [each for each in commits if not _BY_US.search(str(each.get("message")))]
    there: Set[str] = set()
    for each in others if others == commits else ():        # Taking something of ours back ourselves is told by whoever does it.
        there = there - _paths(each, "removed") | _paths(each, "added")
    return _Happened(repository["id"], str(payload.get("ref") or "").removeprefix("refs/heads/"), _undone([each.get("message") for each in commits]) | {f"back to {after}"},
                     frozenset(there), frozenset().union(*(_paths(each, "added", "modified", "removed") for each in others)), payload.get("forced") is True, after)


def _undone(said: Iterable[Any]) -> FrozenSet[str]:
    words = [each for each in said if isinstance(each, str)]
    return frozenset(f"#{number}" for each in words for number in _PULL_REQUEST.findall(each)) | {commit for each in words for commit in _COMMIT.findall(each)}


def _paths(commit: Mapping[str, Any], *what: str) -> Set[str]:
    return {path for name in what if isinstance(commit.get(name), list) for path in commit[name] if isinstance(path, str)}


def _files(row: WebsiteChange) -> List[Mapping[str, Any]]:
    return row.made.get("files") or []


def _ours(row: WebsiteChange) -> Set[str]:
    """The files that came with a change, or went with a removal. When there are none, all that it changed."""
    files = _files(row)
    return {each["path"] for each in files if not (each.get("before") and each.get("after"))} or {each["path"] for each in files}
