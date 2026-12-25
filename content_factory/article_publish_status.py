"""How a written article stands on the founder's website.

An article that MLAI Chat publishes gets its state from ``website_adapter``
(``registry.py``). One from before December 2026 stands in a pull request on
GitHub, or on the website: GitHub's messages (``github_webhook``) move it on.
"""

from urllib.parse import urlsplit

from django.utils import timezone

from .models import ArticlePublishStatus

# written -> pr_open/pr_closed -> merged -> live; never back.
_STATUS_RANK = {
    ArticlePublishStatus.WRITTEN: 0,
    ArticlePublishStatus.PR_OPEN: 1,
    ArticlePublishStatus.PR_CLOSED: 1,
    ArticlePublishStatus.MERGED: 2,
    ArticlePublishStatus.LIVE: 3,
}
# Branch names treated as origin's source-of-truth default branch.
DEFAULT_BRANCH_NAMES = {"main", "master"}


def publish_status_rank(value) -> int:
    return _STATUS_RANK.get(value, 0)


def coerce_pr_number(value):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def article_bucket(article) -> str:
    """Which dashboard bucket a written article belongs to.

    A WrittenArticle has finished authoring, so it is never a "draft": it is
    "published" once it was seen on the website, or its content is confirmed on
    origin's default branch, and otherwise still "publishing".
    """
    return "published" if article.publish_status == ArticlePublishStatus.LIVE or article.on_main_verified_at else "publishing"


def advance_publish_status(article, new_status, *, pr_number=None, pr_merged_at=None, live_url=None):
    """Apply new_status to the article without ever downgrading it.

    pr_open <-> pr_closed share a rank and may flip in either direction
    (PRs get closed and reopened); everything else only moves forward.
    Mutates the instance and returns the list of changed field names —
    callers decide when to save.
    """
    changed = []
    if pr_number and article.pr_number != pr_number:
        article.pr_number = pr_number
        changed.append("pr_number")
    current_rank = publish_status_rank(article.publish_status)
    new_rank = publish_status_rank(new_status)
    pr_flip = {article.publish_status, new_status} <= {
        ArticlePublishStatus.PR_OPEN,
        ArticlePublishStatus.PR_CLOSED,
    }
    if new_status != article.publish_status and (new_rank > current_rank or pr_flip):
        article.publish_status = new_status
        changed.append("publish_status")
    if new_rank >= publish_status_rank(ArticlePublishStatus.MERGED) and pr_merged_at and not article.pr_merged_at:
        article.pr_merged_at = pr_merged_at
        changed.append("pr_merged_at")
    if new_status == ArticlePublishStatus.LIVE:
        if not article.live_verified_at:
            article.live_verified_at = timezone.now()
            changed.append("live_verified_at")
        if live_url and article.live_url != live_url:
            article.live_url = live_url
            changed.append("live_url")
        if live_url and article.canonical_url != live_url:
            article.canonical_url = live_url
            changed.append("canonical_url")
        live_path = urlsplit(str(live_url or "")).path if live_url else ""
        if live_path and article.canonical_path != live_path:
            article.canonical_path = live_path
            changed.append("canonical_path")
    return changed


def _apply_on_main_evidence(article, pr_state, now):
    """Record the authoritative on-main facts from a PR's GitHub state.

    A PR shown as merged into origin's default branch means its merge commit —
    and therefore the article's files — are on main. That is the source of truth
    the dashboard's "published" bucket gates on. Captures the merge commit even
    for non-default-branch merges (useful evidence) but only sets
    on_main_verified_at for a default-branch merge. Never downgrades.

    An explicit "default_branch" in pr_state (GitHub's messages name the repo's
    real default) is authoritative; otherwise the common names count.
    """
    changed = set()
    merge_commit_sha = str(pr_state.get("merge_commit_sha") or "").strip()
    if merge_commit_sha and article.merge_commit_sha != merge_commit_sha:
        article.merge_commit_sha = merge_commit_sha
        changed.add("merge_commit_sha")
    base_ref = str(pr_state.get("base_ref") or "").strip().lower()
    default_branch = str(pr_state.get("default_branch") or "").strip().lower()
    on_default_branch = base_ref == default_branch if default_branch else base_ref in DEFAULT_BRANCH_NAMES
    merged_into_main = pr_state.get("status") == ArticlePublishStatus.MERGED and on_default_branch
    if merged_into_main and not article.on_main_verified_at:
        article.on_main_verified_at = now
        article.on_main_commit_sha = merge_commit_sha
        changed.update({"on_main_verified_at", "on_main_commit_sha"})
    return changed


def apply_pull_request_state(article, pr_state, *, now=None):
    """Apply a PR's state, as GitHub's message tells it, to an article.

    Advances the publish status and records the authoritative on-main facts when
    the PR merged into the default branch. pr_state keys: status, number,
    merged_at, merge_commit_sha, base_ref, and optionally default_branch. Mutates
    the instance; returns the set of changed field names (callers save).
    """
    now = now or timezone.now()
    changed = set(
        advance_publish_status(
            article,
            pr_state["status"],
            pr_number=pr_state.get("number"),
            pr_merged_at=pr_state.get("merged_at"),
        )
    )
    changed.update(_apply_on_main_evidence(article, pr_state, now))
    return changed
