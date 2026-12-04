"""Read one unchanged directory template through the website's repository installation."""

import base64
from hashlib import sha1
from pathlib import PurePosixPath
import re

from integrations import http_client
from integrations.services.github_app import GitHubAppTokenError
from integrations.services.github_connections import read_bound_repository
from .website_contract import WebsiteAuthorityError
from .website_abandoned_update import _changed, _unavailable

LIMIT = 512 * 1024


def _read(site, endpoint):
    try:
        reply = read_bound_repository(site, f"https://api.github.com/repos/{site.github_repo}/git/{endpoint}")
        if reply.status_code == 404:
            raise _changed()
        if reply.status_code != 200:
            raise _unavailable()
        value = reply.json()
        if not isinstance(value, dict):
            raise _unavailable()
        return value
    except WebsiteAuthorityError:
        raise
    except (GitHubAppTokenError, OSError, ValueError, http_client.RequestException) as exc:
        raise _unavailable() from exc


def listing_paths(root, route):
    if (
        not isinstance(route, str)
        or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+/?", route)
        or PurePosixPath(root).is_absolute()
        or ".." in PurePosixPath(root).parts
    ):
        raise _changed()
    slug = route.strip("/")
    return {
        str(PurePosixPath(root, prefix, path))
        for prefix, suffix in (("", "html"), ("public", "html"), ("src/pages", "astro"))
        for path in (f"{slug}.{suffix}", f"{slug}/index.{suffix}")
    }


def listing_identity(tree, paths):
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise _changed()
    entries = [entry for entry in tree["tree"] if entry.get("path") in paths]
    if len(entries) != 1:
        raise _changed()
    entry = entries[0]
    if (
        entry.get("type") != "blob"
        or entry.get("mode") not in {"100644", "100755"}
        or type(entry.get("size")) is not int
        or not 0 < entry["size"] <= LIMIT
        or not re.fullmatch("[a-f0-9]{40}", str(entry.get("sha")))
    ):
        raise _changed()
    return entry["path"], entry["sha"], entry["size"]


def unchanged_listing(site, route, *commits):
    paths = listing_paths(site.app_root, route)
    identities = set()
    for commit in set(commits):
        if not re.fullmatch("[a-f0-9]{40}", commit):
            raise _changed()
        identities.add(listing_identity(_read(site, f"trees/{commit}?recursive=1"), paths))
    if len(identities) != 1:
        raise _changed()
    _, blob, size = identities.pop()
    data = _read(site, f"blobs/{blob}")
    if data.get("encoding") != "base64" or data.get("size") != size or data.get("sha") != blob:
        raise _changed()
    try:
        raw = base64.b64decode(data["content"].replace("\n", ""), validate=True)
        if len(raw) != size or sha1(f"blob {size}\0".encode() + raw).hexdigest() != blob:
            raise _changed()
        return blob, raw.decode("utf-8")
    except (KeyError, AttributeError, ValueError) as exc:
        raise _changed() from exc
