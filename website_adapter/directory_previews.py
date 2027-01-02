"""Private, renewable review grants, bound to this connection and the exact job manifest."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
import time
from urllib.parse import quote

from django.core import signing
from django.core.cache import cache
from django.http import HttpResponse

from . import directory_jobs as jobs, files
from .directory_contract import CAPABILITY, VIEWS, WIDTHS, digest, public, same_place
from .models import WebsiteJob

_IMAGE = "website-directory-picture-1"
_DURATION = timedelta(hours=2)
_SAME = timedelta(hours=1)              # An address stays the same for this long, so a screen that asks again doesn't load the page again.
logger = logging.getLogger(__name__)


class _AsOf(signing.TimestampSigner):
    def __init__(self, moment, **how):
        super().__init__(**how)
        self.moment = moment

    def timestamp(self):
        return signing.b62_encode(self.moment)


def sign(grant, salt, moment):
    """``signing.dumps`` as of an earlier moment: the same page, person and moment always make the same address. Its age
    counts from there when ``signing.loads`` reads it."""
    return _AsOf(moment, salt=salt).sign_object(grant, compress=True)


def moment_of(key, user, company_id):
    """Since when the addresses that somebody has of a preview are good. Only this is kept, for an hour, and never an address:
    each read makes them again from what is true now. So every address that we give has an hour left, or more."""
    name = f"website_adapter:directory:{user.pk}:{company_id}:{key['previewId']}"
    return cache.get_or_set(name, lambda: int(time.time()), _SAME.total_seconds())


def _file(job, view, identity, extension, key, checksum):
    """A manifest cannot borrow another job, viewport, path or variant's upload."""
    value = view.get(checksum)
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value):
        return ""
    address = f"{files.folder_of(job)}{identity}-{value[:14]}{extension}"
    return address if view.get(key) == address else ""


def _path_matches(view, destination, result):
    path = view.get("path")
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return False
    target = view.get("target")
    if target in ("home", "built_home", "public_home"):
        return path == "/"
    url = destination.get("list") if target == "list" else result.get("articleUrl") or destination.get("detailExample")
    return same_place(str(destination.get("resolved") or "").rstrip("/") + path, url)


def with_title(article, package):
    """Only name the exact copy that was checked or sent, never a newer draft."""
    if (package and package.get("article_id") == article["id"] and package.get("version") == article["version"]
            and package.get("date") == article["day"] and isinstance(package.get("title"), str) and package["title"].strip()):
        author = package.get("author")
        name = author.get("name") if isinstance(author, dict) else None
        byline = {"byline": name.strip()} if isinstance(name, str) and name.strip() else {}
        return {**article, "title": package["title"], **byline}
    return article


def views(job, rev, *, user=None, company=None, real=False, kept_pages=None):
    """Private signing happens only when serving the full opted-in read."""
    if not job:
        return []
    result = job.result.get("directory") or {}
    destination = result.get("destination") or job.request[CAPABILITY].get("proposal", {}).get("destination") or {}
    context = {key: result.get(key) for key in ("revision", "generation", "connectionId", "organizationId", "repositoryId",
                                               "targetRevision", "jobId", "attempt")}
    found = []
    for manifest in result.get("previews", []):
        variant = manifest.get("variant")
        if (variant not in VIEWS or (variant == "real") != real
                or manifest.get("revision") != job.request[CAPABILITY]["revision"]):
            continue
        identity = digest([str(job.pk), rev, manifest, result.get("articleId"), result.get("version"), result.get("day")])
        key = {"job": str(job.pk), "revision": rev, "previewId": identity}
        moment = moment_of(key, user, company.pk) if user and company else int(time.time())
        expiry = datetime.fromtimestamp(moment, timezone.utc) + _DURATION
        preview = {"previewId": identity, "revision": rev, "variant": variant, "expiresAt": expiry.isoformat(), "views": []}
        if real:
            article = {"id": result["articleId"], "version": result["version"], "day": result["day"],
                       "url": public(result.get("articleUrl"))}
            preview["articles"] = [with_title(article, next(iter(job.request.get("articles") or []), None))]
        kept = manifest.get("views") or []
        seen = set()
        for view in kept:
            target, width = view.get("target"), view.get("width")
            if width not in WIDTHS or target not in ("home", "list", "article", "built_home", "public_home") or (target, width) in seen:
                continue
            seen.add((target, width))
            label = f"d-{digest([context, view.get('path')])[:14]}-{variant}-{target.replace('_', '-')}-{width}"
            picture = _file(job, view, label, ".jpg", "assetId", "sha256")
            snapshot = _file(job, view, label, ".html.gz", "snapshotId", "snapshotSha256")
            available = view.get("state") == "available" and bool(picture or snapshot) and _path_matches(view, destination, result)
            if available and snapshot and kept_pages is not None:
                kept_pages.append({"address": snapshot, "page": view["path"].rstrip("/") or "/", "directory": key,
                                   "width": "computer" if width == 1280 else "phone"})
            item = {"target": target, "width": width, "path": str(view.get("path") or "")[:1000],
                    "state": "available" if available else "missing", "assetId": digest([identity, target, width])}
            if available and user and company:
                if picture:
                    token = sign({"file": picture, "user": user.pk, "company": str(company.pk), "directory": key}, _IMAGE, moment)
                    item["url"] = f"/api/v1/my-startup/website/directory/image/{quote(token, safe='')}/"
                if snapshot:
                    from founder_articles import built
                    item["page"] = built.directory_link(snapshot, key, width, public(destination.get("resolved")), [str(e.get("path") or "") for e in kept], user, company.pk, moment)
            preview["views"].append(item)
        found.append(preview)
    return found


def checks(website, rev, only=None):
    """Newest job per requested article. Never fall back past a failed or superseded capture."""
    from . import publishing

    if only is not None and not only:
        return []
    found = WebsiteJob.objects.filter(connection=website.connection, kind=WebsiteJob.CHECK,
                                      request__directory_v1__revision=rev, request__directory_v1__action="check")
    if only is not None:
        found = found.filter(request__directory_v1__articleId__in=only)
    latest = {}
    for job in found.defer("saved").order_by("-created_at")[:100]:
        latest.setdefault(job.request[CAPABILITY]["articleId"], job)
    if not latest:
        return []
    organization = website.connection.organization
    today, written = publishing.day_of(organization), publishing._written()
    ready = []
    for article in publishing._articles(organization, list(latest)):
        job = latest[str(article.pk)]
        result = job.result.get("directory") or {}
        plan = job.request[CAPABILITY]
        entry = next((row for row in website.rows if str(row.pk) == result.get("entry")), None)
        if (job.state == WebsiteJob.DONE and not result.get("blockedStep") and jobs.matches_job(job, result)
                and all(result.get(key) == plan["proposal"].get(key) for key in ("methodDigest", "setupDigest", "setupId"))
                and entry and entry.made.get("digest") == result.get("articleDigest") and entry.state == entry.WAITING
                and entry.article_id == result.get("articleId") and entry.article_version == result.get("version")
                and entry.made.get("date") == result.get("day") and bool(result.get("preparedCommit"))
                and entry.on_top_of == ([str(website.setup.pk)] if website.brings_page else [])
                and [f.get("path") for f in entry.made.get("files", [])] == result.get("articlePaths")
                and result.get("day") == today and result.get("articleId") == str(article.pk)
                and result.get("version") == written.version(article) and public(result.get("articleUrl"))
                and job.request.get("articles") == [{**written.package_of(article), "date": today}]
                and result.get("packageDigest") == digest(job.request["articles"][0])
                and job.request[CAPABILITY].get("baseRelease") == jobs.state(website.record).get("lastVerified", {}).get("releaseId")):
            ready.append(job)
    return ready


def valid(grant, owner):
    """Check revocation and asset ownership again on redemption, including older signed links."""
    from . import publishing
    from organizations.models import Organization

    key = grant["directory"]
    website = publishing.Website(Organization.objects.get(pk=owner))
    if not jobs.protected(website.record) or website.connection.state != website.connection.State.CONNECTED:
        return False
    job, proposal, rev = jobs.current(website)
    if not proposal or key["revision"] != rev or jobs.state(website.record).get("pending"):
        return False
    if str(job.pk) != key["job"]:
        job = WebsiteJob.objects.filter(pk=key["job"], connection=website.connection, kind=WebsiteJob.CHECK).first()
        if not job or job not in checks(website, rev, [job.request[CAPABILITY]["articleId"]]):
            return False
    return any(item["previewId"] == key["previewId"] for item in views(job, rev, real=job.kind == WebsiteJob.CHECK))


def image(request, token):
    """A signed visitor grant just like built-page, with live membership and revision checks."""
    from core.firebase_utils import download_storage_object_bytes
    from core.models import User
    from founder_articles.lease import may_read

    response = HttpResponse(status=410)
    try:
        grant = signing.loads(token, salt=_IMAGE, max_age=_DURATION.total_seconds())
        user = User.objects.filter(pk=grant["user"], is_active=True).first()
        owner = WebsiteJob.objects.filter(pk=grant["directory"]["job"]).values_list("connection__organization_id", flat=True).first()
        if user and owner and may_read(user, grant["company"], owner) and valid(grant, owner):
            response = HttpResponse(download_storage_object_bytes(grant["file"]), content_type="image/jpeg")
    except (signing.BadSignature, KeyError, ValueError, FileNotFoundError):
        pass
    except Exception:
        logger.exception("Directory picture unavailable")
    response["Cache-Control"] = "private, no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Content-Type-Options"] = "nosniff"
    return response
