"""Pure identity and evidence rules shared by the API and the worker lease boundary."""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import json
from urllib.parse import unquote, urljoin, urlsplit


CAPABILITY = "directory_v1"
PRIVATE = "_directory_v1"
WIDTHS = (390, 1280)
VIEWS = {
    "current": ("public_home", "built_home"),
    "sample": ("home", "list", "article"),
    "empty": ("home", "list"),
    "real": ("home", "list", "article"),
}


def digest(value):
    """Canonical identity for durable JSON, independent of database key ordering."""
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def public(value):
    """Only show plain visitor addresses. In particular never echo a private storage query."""
    if not isinstance(value, str) or len(value) > 2000 or any(c.isspace() or ord(c) < 32 or c == "\\" for c in value):
        return ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None and not parsed.query
                and not parsed.fragment and ".." not in unquote(parsed.path).split("/") and "\\" not in unquote(parsed.path)):
            return value
    except ValueError:
        pass
    return ""


def same_place(first, second):
    return bool(public(first) and public(second) and first.rstrip("/") == second.rstrip("/"))


def same_site(first, second):
    """Use the worker's www and HTTPS policy without dropping project subpaths."""
    if not public(first) or not public(second):
        return False
    left, right = urlsplit(first), urlsplit(second)
    return (left.netloc.lower().removeprefix("www.") == right.netloc.lower().removeprefix("www.")
            and left.path.rstrip("/") == right.path.rstrip("/") and right.scheme == "https")


def corroborated(comparison, destination):
    """An inconclusive match can only be confirmed against an independent, exact deployment."""
    proof = comparison.get("deployment") or {}
    return (comparison.get("state") == "unknown" and proof.get("verified") is True
            and bool(destination.get("repositoryId") and destination.get("branch") and comparison.get("checkedAt"))
            and same_site(destination.get("requested"), destination.get("resolved"))
            and all(proof.get(key) == destination.get(key) for key in ("repositoryId", "branch", "folder"))
            and same_place(proof.get("url"), destination.get("resolved")))


def usable(preview):
    """Both widths are required. Either a snapshot or a picture suffices per view."""
    variant = preview.get("variant")
    seen = {(view["target"], view["width"]) for view in preview.get("views", []) if view.get("state") == "available"}
    return variant in VIEWS and all((target, width) in seen for target in VIEWS[variant] for width in WIDTHS)


def exact(action, *, intent, preview, page, articles, day):
    """One immutable effect, including the civil day reviewed with the actual article."""
    if action.get("action") != "publish" or action.get("intent") != intent or action.get("previewId") != preview:
        return False
    if action.get("articlesPage", "") != page or bool(page) != (intent in ("empty", "with_article")):
        return False
    if intent == "empty":
        return not articles and not day
    return (intent in ("with_article", "article") and len(articles) == 1 and day and action.get("day") == day
            and action.get("articles") == [{"id": articles[0]["id"], "version": articles[0]["version"]}])


def _observed(value, since, now):
    try:
        at = datetime.fromisoformat(value)
        return since - timedelta(seconds=5) <= at <= now + timedelta(seconds=5)
    except (ValueError, TypeError):
        return False


def confirmed_targets(plan, release, since, now, *, package=None):
    """One proof or None for each required page, even when only some are visible."""
    targets = release.get("targets") or []
    if (release.get("releaseId") != plan.get("releaseId") or release.get("intent") != plan["intent"]
            or release.get("landed") is not True or not targets):
        return []
    destination = plan["proposal"]["destination"]
    home = destination["resolved"]
    if not public(home):
        return []

    def address(path):
        # Page addresses are relative to the selected application, not the domain.
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                or ".." in unquote(path).split("/") or "\\" in unquote(path)):
            return ""
        return urljoin(home.rstrip("/") + "/", path.lstrip("/"))

    pages = release.get("pages") or []
    def proven(role, url, link=None, version=None):
        matches = [item for item in targets if item.get("role") == role and same_place(item.get("url"), url)]
        if len(matches) != 1:
            return None
        target = matches[0]
        if (target.get("state") != "verified" or target.get("canonical") is not True or target.get("fresh") is not True
                or not _observed(target.get("checkedAt"), since, now)):
            return None
        page = next((item for item in pages if (item.get("evidence") or {}).get("role") == role
                     and same_place(address(item.get("address")), url)), None)
        if not page:
            return None
        evidence = page["evidence"]
        if link and not any(same_place(address(path), link) for path in evidence.get("links", [])):
            return None
        if role == "article":
            words = page.get("words") or []
            if not (version and version == target.get("expectedVersion") == evidence.get("expectedVersion")
                    and isinstance(words, list) and len(words) > 1 and isinstance(words[0], str) and words[0].strip()
                    and any(isinstance(word, str) and word.strip() and word != words[0] for word in words[1:])
                    and (package is None or package.get("title") == words[0])):
                return None
        if role == "list" and plan["intent"] == "empty":
            if not (target.get("empty") is True and evidence.get("empty") is True and not evidence.get("links")
                    and plan["proposal"].get("emptyMessage") in (page.get("words") or [])):
                return None
        return digest(target)

    listing = destination["list"]
    effects = plan["proposal"].get("effects") or {}
    proofs = []
    if effects.get("navigation") or plan["proposal"].get("navigation"):
        proofs.append(proven("home", home, listing))
    checked = plan.get("checked") or {}
    article = checked.get("articleUrl")
    discovery = set(effects.get("discovery", [])) | {address(path) for path in plan["proposal"].get("discovery", [])}
    advertised = listing if plan["intent"] == "empty" else article
    if plan["intent"] != "empty" and (not public(article) or same_place(article, listing)):
        return []
    proofs.extend(proven("discovery", url, advertised) for url in discovery)
    if plan["intent"] == "empty":
        return [*proofs, proven("list", listing)]
    return [*proofs, proven("list", listing, article), proven("article", article, version=checked.get("version"))]


def verified(plan, release, since, now, *, package=None):
    """A merge, HTTP 200, or article without a current list is insufficient."""
    proofs = confirmed_targets(plan, release, since, now, package=package)
    return bool(release.get("state") == "verified" and proofs and all(proofs) and len(proofs) == len(release["targets"]))
