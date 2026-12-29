"""Which of a founder's repositories holds their website.

GitHub's own list says most of it: the address that a repository is given there, its name, its language and the last push.
Where that isn't enough, a few files at the top of the likeliest ones are read, with a key that opens only that repository
and only to read. A host is often told there which address it serves. Nothing here chooses one: ``back_from_github.py``
says when we are sure.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta, timezone as datetime_timezone
from urllib.parse import quote, urlsplit

from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

PROBE_LIMIT = 5
PROBE_READ_LIMIT = 3
PROBE_MAX_BYTES = 64 * 1024
PROBE_CACHE_SECONDS = 600

HOST_CONFIG_FILES = ("CNAME", "wrangler.toml", "wrangler.json", "wrangler.jsonc", "vercel.json", "netlify.toml")
FRAMEWORK_MANIFESTS = frozenset({
    "package.json", "gemfile", "hugo.toml", "hugo.yaml", "_config.yml", "mkdocs.yml", "pelicanconf.py",
    "composer.json", "astro.config.mjs", "astro.config.ts", "next.config.js", "next.config.mjs", "next.config.ts",
    "gatsby-config.js", "gatsby-config.ts", "nuxt.config.ts", "nuxt.config.js", "svelte.config.js",
    "vite.config.ts", "vite.config.js", "eleventy.config.js", ".eleventy.js", "index.html",
})
WEB_LANGUAGES = frozenset({"typescript", "javascript", "html", "css", "astro", "vue", "svelte", "mdx", "scss"})
WEB_TOPICS = frozenset({"website", "nextjs", "astro", "hugo", "jekyll", "gatsby", "react"})


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _host(value) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        host = urlsplit(text).hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.").rstrip(".")


def _slug(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _pushed_at(repo):
    try:
        stamp = parse_datetime(str(repo.get("pushedAt") or repo.get("pushed_at") or ""))
    except ValueError:
        return None
    if stamp is not None and timezone.is_naive(stamp):
        stamp = timezone.make_aware(stamp, timezone=datetime_timezone.utc)
    return stamp


def _full_name(repo) -> str:
    return str(repo.get("fullName") or repo.get("full_name") or "").strip()


def _score(repo, *, domain, brand, hints, now):
    """(score, reasons) for one repository."""
    score, reasons = 0, []
    site = _host(domain)
    label = site.split(".", 1)[0] if site else ""
    slug = _slug(str(repo.get("name") or _full_name(repo).split("/")[-1]))
    if site and _host(repo.get("homepage")) == site:
        score += 100
        reasons.append("homepage_matches_domain")
    hint = _mapping(hints.get(_full_name(repo).lower()))
    if hint.get("domainInConfig"):
        score += 80
        reasons.append("domain_in_host_config")
    if site and slug and slug in {_slug(site), _slug(site.replace(".", "-"))}:
        score += 50
        reasons.append("name_matches_domain")
    elif slug and slug in {_slug(label), _slug(brand)} - {""}:
        score += 40
        reasons.append("name_matches_brand")
    elif slug and any(token and len(token) >= 3 and token in slug for token in {_slug(label), _slug(brand)}):
        score += 20
        reasons.append("name_contains_brand")
    if hint.get("frameworkManifest"):
        score += 15
        reasons.append("framework_manifest")
    language = str(repo.get("language") or "").lower()
    values = repo.get("topics")
    topics = {item.lower() for item in values if isinstance(item, str)} if isinstance(values, list) else set()
    if language in WEB_LANGUAGES or topics & WEB_TOPICS:
        score += 10
        reasons.append("web_language")
    pushed = _pushed_at(repo)
    if pushed is not None:
        age = now - pushed
        bonus = 15 if age <= timedelta(days=30) else 8 if age <= timedelta(days=90) else 3 if age <= timedelta(days=365) else 0
        if bonus:
            score += bonus
            reasons.append("recently_pushed")
    if repo.get("archived") is True:
        score -= 100
        reasons.append("archived")
    if repo.get("fork") is True:
        score -= 30
        reasons.append("fork")
    return score, reasons


def rank_repositories(repos, *, domain="", brand="", hints=None, now=None) -> list[dict]:
    """Every repository with its score and reasons, best first (stable for equal scores).

    ``hints`` maps a lower-cased ``owner/name`` to :func:`host_config_hints` output.
    Pure: no network, no database.
    """
    now = now or timezone.now()
    hints = hints if isinstance(hints, dict) else {}
    ranked = []
    for index, repo in enumerate(repo for repo in repos or [] if isinstance(repo, dict) and _full_name(repo)):
        score, reasons = _score(repo, domain=domain, brand=brand, hints=hints, now=now)
        ranked.append({"fullName": _full_name(repo), "score": score, "reasons": reasons, "_order": index, "_pushed": _pushed_at(repo)})
    ranked.sort(key=lambda row: (-row["score"], -(row["_pushed"].timestamp() if row["_pushed"] else 0), row["_order"]))
    for row in ranked:
        row.pop("_order")
        row.pop("_pushed")
    return ranked


# --- what a few files say -------------------------------------------------------------------------------------------

def _probe_one(repo, *, domain, reader):
    """Hints for one candidate from its root listing and up to three host-config reads."""
    listing = reader(repo, "")
    if not isinstance(listing, list):
        return {}
    names = {str(item.get("name") or ""): str(item.get("type") or "") for item in listing if isinstance(item, dict)}
    lowered = {name.lower() for name, kind in names.items() if kind == "file"}
    hint = {"frameworkManifest": bool(lowered & FRAMEWORK_MANIFESTS), "domainInConfig": False, "configFile": None}
    site = _host(domain)
    reads = 0
    for name in HOST_CONFIG_FILES:
        if not site or names.get(name) != "file" or reads >= PROBE_READ_LIMIT:
            continue
        reads += 1
        text = reader(repo, name)
        if isinstance(text, str) and _mentions_domain(text[:PROBE_MAX_BYTES], site):
            hint.update(domainInConfig=True, configFile=name)
            break
    return hint


def _mentions_domain(text, site) -> bool:
    pattern = r"(?<![a-z0-9.-])(?:www\.)?" + re.escape(site) + r"(?![a-z0-9-])"
    return re.search(pattern, text.lower()) is not None


def host_config_hints(repos, ranked, *, domain, reader=None) -> dict:
    """Probe the top :data:`PROBE_LIMIT` non-archived candidates; never raises.

    ``reader(repo_dict, path)`` returns the root listing (``path == ""``) or a
    file's text, or None. The default reader mints a read-only installation
    token per candidate and deletes it after use. Results are cached per
    repository, push time and domain.
    """
    by_name = {_full_name(repo).lower(): repo for repo in repos or [] if isinstance(repo, dict)}
    hints = {}
    candidates = [row["fullName"] for row in ranked if "archived" not in row["reasons"]][:PROBE_LIMIT]
    for full_name in candidates:
        repo = by_name.get(full_name.lower())
        if repo is None:
            continue
        key = "website-repository-hints-v1:" + ":".join(str(part) for part in (
            repo.get("installationId") or repo.get("installation_id"), repo.get("id"), full_name.lower(),
            repo.get("pushedAt") or repo.get("pushed_at"), _host(domain)))
        cached = cache.get(key)
        if isinstance(cached, dict):
            hints[full_name.lower()] = cached
            continue
        try:
            if reader is not None:
                hint = _probe_one(repo, domain=domain, reader=reader)
            else:
                with _ReadOnlyReader(repo) as read:
                    hint = _probe_one(repo, domain=domain, reader=read)
        except Exception:  # noqa: BLE001 - a hint is advice, never a gate
            logger.info("website_repository_hint_unavailable")
            continue
        cache.set(key, hint, PROBE_CACHE_SECONDS)
        hints[full_name.lower()] = hint
    return hints


class _ReadOnlyReader:
    """A read-only, repository-scoped installation token for one candidate's probe."""

    def __init__(self, repo):
        self.repo = repo
        self.credential = None

    def __enter__(self):
        from integrations.services.github_app import create_installation_access_token
        repository_id = self.repo.get("id")
        self.credential = create_installation_access_token(
            installation_id=str(self.repo.get("installationId") or self.repo.get("installation_id") or ""),
            repository=_full_name(self.repo), permission_mode="read", use_cache=False,
            repository_id=repository_id if type(repository_id) is int and repository_id > 0 else None)
        return self.read

    def __exit__(self, *exc):
        from integrations import http_client
        if self.credential is not None:
            try:
                http_client.delete("https://api.github.com/installation/token",
                                   headers={"Authorization": f"Bearer {self.credential.token}"}, timeout=(3, 8))
            except Exception:  # noqa: BLE001
                pass
        return False

    def read(self, repo, path):
        from integrations import http_client
        url = f"https://api.github.com/repos/{quote(_full_name(repo), safe='/')}/contents/{quote(path, safe='/')}"
        accept = "application/vnd.github+json" if not path else "application/vnd.github.raw+json"
        response = http_client.get(url, headers={"Authorization": f"Bearer {self.credential.token}", "Accept": accept,
                                                 "X-GitHub-Api-Version": "2022-11-28"}, timeout=(3, 8), allow_redirects=False)
        if response.status_code != 200:
            return None
        if not path:
            return response.json()
        return response.text[:PROBE_MAX_BYTES] if len(response.content or b"") <= PROBE_MAX_BYTES else None


def public_address(value):
    """Return a comparable safe, full website address, retaining case-sensitive paths."""
    from .connecting import _HOST
    if (not isinstance(value, str) or not value or len(value) > 2048
            or any(ch.isspace() or ord(ch) < 32 for ch in value) or "\\" in value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme not in ("https", "http") or not url.hostname or not _HOST.fullmatch(url.hostname.rstrip("."))
                or url.netloc.lower() != url.hostname
                or url.username is not None or url.password is not None or url.query or url.fragment
                or url.port is not None or any(piece in (".", "..") for piece in url.path.split("/"))
                or "%" in url.path or "//" in url.path):
            return None
    except ValueError:
        return None
    return f"{url.scheme}://{url.hostname.rstrip('.')}{url.path.rstrip('/')}/"


def exact_address(repo, address):
    """A homepage without the correct public path is only a ranking hint."""
    target = public_address(address)
    return bool(target and public_address(repo.get("homepage")) == target)


def hosted_at(repo, address, token):
    """Verify a live GitHub Pages deployment against its actual project and branch.

    Other hosts without an independent mapping require the founder to choose.
    A configuration string, cached hint or repository name is insufficient.
    """
    from . import access
    if not token or not repo.get("has_pages") or not repo.get("default_branch") or repo.get("fork"):
        return False
    try:
        path = f"repos/{quote(_full_name(repo), safe='/')}/pages"
        page = access._read(access.as_user(token, path, budget=access.ReadBudget(1)))
    except access.NoAccess:
        return False
    source = _mapping(page.get("source"))
    return (page.get("status") == "built" and source.get("branch") == repo["default_branch"]
            and source.get("path") == "/" and public_address(page.get("html_url")) == public_address(address)
            and exact_address(repo, address))
