"""Inventory and validate a reversible, site-scoped article removal before approval."""
import base64
import binascii
import hashlib
import json
import re
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Count

from .models import ArticlePublishStatus, WrittenArticle
from .website_contract import SHA_PATTERN, WebsiteAuthorityError, safe_repository_path
from .website_models import WebsiteConnectionOperation

ACTION = "remove-articles"
IN_FLIGHT = ("applying", "awaiting_merge", "awaiting_deployment")
PUBLISHED = (ArticlePublishStatus.MERGED, ArticlePublishStatus.LIVE)
DIGEST = re.compile("[a-f0-9]{64}")


def digest(value):
    """Hash the entire server-owned review, without truncating nested effects."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def invalid(reason="The website changed. Review the removal again."):
    return WebsiteAuthorityError("cleanup_proposal_changed", reason)


def archive_records(organization):
    """Use completed placement receipts as tombstones, independent of mutable publication polling."""
    receipts = WebsiteConnectionOperation.objects.filter(
        connection__organization=organization, action=ACTION, state="completed",
    ).exclude(payload__scope="withdraw").values_list("payload__inventory__selected", flat=True)
    return {item["id"]: item for rows in receipts if rows for item in rows}


def _previous(organization):
    from .website_reset import retained_placements
    return retained_placements(getattr(organization, "pk", organization))


def inactive_placements(organization):
    """Keep old-site publications separate from private archives and the currently selected website."""
    return {**_previous(organization), **archive_records(organization)}


def archived_run(organization_id, run):
    """A retained source or child may be read, never re-approved or dispatched again."""
    # Only persisted runs (or a known run id) can have an archived placement.
    if not organization_id or (not isinstance(run, str) and getattr(getattr(run, "_state", None), "adding", True)):
        return False
    request = getattr(run, "run_request", None)
    request = request if isinstance(request, dict) else {}
    ids = {str(getattr(run, "run_id", run))}
    ids.update(str(request[k]) for k in ("source_run_id", "sourceRunId", "parent_run_id", "parentRunId")
               if request.get(k))
    return any(row.get("sourceRunId") in ids or row.get("run_id") in ids
               for row in inactive_placements(organization_id).values())


def current_articles(organization):
    return WrittenArticle.objects.filter(organization=organization).exclude(pk__in=inactive_placements(organization))


def shown_articles(organization):
    """The current articles that a founder still sees here: all but the ones they deleted and the ones that are still being written.

    A deleted one may still be live, on a website they disconnected. Its topic stays covered. One that is still being
    written is shown as that. These lists would say that it was approved and is on its way to the website.
    """
    from founder_articles.publishing import being_written, deleted_runs

    return (current_articles(organization).exclude(source_run_id__in=deleted_runs(organization))
            .exclude(source_run_id__in=being_written(organization)))


def can_manage(site, user):
    """Mirror the operator check for the owner-facing action projection and API."""
    from founder_tools.services import user_may_use_organization
    return bool(user and user.is_active and user.pk == site.authorized_by_id
                and user_may_use_organization(user, site.organization))


def removal_enabled(site, *, bulk=False):
    """Keep the exact canary connection available with public admission closed."""
    if site is None or site.pk is None:
        return False
    if str(site.pk) == settings.ARTICLES_WEBSITE_REMOVAL_CANARY_CONNECTION:
        return True
    return settings.ARTICLES_WEBSITE_REMOVAL_ENABLED and (
        not bulk or settings.ARTICLES_WEBSITE_BULK_REMOVAL_ENABLED
    )


def capabilities(config, *, user=None):
    if not config or not config.organization_id:
        return {"removalEnabled": False, "bulkRemovalEnabled": False, "publishedCount": 0, "archivedCount": 0, "draftCount": 0}
    archive = archive_records(config.organization_id)
    previous = {key: row for key, row in _previous(config.organization_id).items() if key not in archive}
    last = next(reversed(previous.values()), {})
    old_site = ({key: last.get(key) for key in ("githubRepo", "branch", "appRoot", "siteUrl")}
                if last.get("sourceVerified") is True else None)
    counts = dict(WrittenArticle.objects.filter(organization_id=config.organization_id)
                  .exclude(pk__in=[*archive, *previous]).values("publish_status").annotate(total=Count("pk"))
                  .values_list("publish_status", "total"))
    site = config.website_connection
    enabled = bool(removal_enabled(site) and can_manage(site, user))
    return {"removalEnabled": enabled,
            "bulkRemovalEnabled": enabled and removal_enabled(site, bulk=True),
            "previousPublishedCount": sum(row.get("published") is True for row in previous.values()), "previousSite": old_site,
            "archivedCount": len(archive), "publishedCount": sum(counts.get(k, 0) for k in PUBLISHED),
            "draftCount": counts.get(ArticlePublishStatus.WRITTEN, 0) + counts.get(ArticlePublishStatus.PR_CLOSED, 0)}


def public_path(path):
    if (not isinstance(path, str) or not path.startswith("/") or "//" in path or ".." in path
            or any(c in path for c in ("?", "#", "%", "\\"))
            or any(ord(c) < 33 or ord(c) == 127 for c in path)):
        raise invalid("We couldn’t verify every page address. Nothing has been removed.")
    return path


def _paths(article, domain):
    paths = []
    for value in (article.live_url, article.canonical_url, article.canonical_path, article.article_url):
        if not value:
            continue
        if not value.startswith("/"):
            parsed = urlsplit(value)
            if (parsed.scheme != "https" or parsed.netloc.lower() not in {domain, "www." + domain.removeprefix("www.")}
                    or parsed.query or parsed.fragment):
                raise invalid("This article has another website address. Check it before removal.")
            value = parsed.path
        paths.append(public_path(value))
    if not paths or "/" in paths:
        raise invalid("We couldn’t verify the original website address for every article.")
    return sorted(set(paths))


def binding(site):
    return {"connection": str(site.pk), "generation": site.generation, "revision": site.configuration_version,
            "repository": site.github_repo, "repository_id": site.repository_id, "branch": site.branch,
            "app_root": site.app_root or ".", "domain": site.organization.domain.lower(),
            "origin": site.site_url, "installation_id": site.installation_id, "state": site.state}


def _entry(article, site):
    paths = _paths(article, site.organization.domain)
    mutations = site.repository_mutations.filter(pr_url=article.pr_url).exclude(run_id="") if article.pr_url else None
    run_ids = set(mutations.values_list("run_id", flat=True)) if mutations is not None else set()
    if len(run_ids) > 1:
        raise invalid("Several changes match this article. Review its publishing history first.")
    return {"id": str(article.pk), "title": article.title,
            "url": "https://" + site.organization.domain + paths[0],
            "paths": paths, "content_path": safe_repository_path(article.content_path),
            "run_id": next(iter(run_ids), article.source_run_id), "analytics_id": str(article.analytics_id),
            "sourceRunId": article.source_run_id, "pr_url": article.pr_url or "",
            "revision": article.merge_commit_sha or article.on_main_commit_sha,
            "publish_status": article.publish_status}


def _directory(site, config):
    target = site.targets.order_by("-generation", "-version", "-created_at").first()
    contract = target.contract if target else {}
    setup = config.article_system or {}
    path = contract.get("route_path") or contract.get("public_path") or setup.get("route_path") or setup.get("routePath")
    if not path or path == "/":
        raise invalid("We need to verify which page lists these articles.")
    return public_path(path)


def inventory(site, config, scope, article_id):
    """Freeze target, full selected and retained sets, and affected scheduling preferences."""
    if site.site_url:
        origin = urlsplit(site.site_url)
        if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
                or origin.hostname.removeprefix("www.") != site.organization.domain.lower().removeprefix("www.")):
            raise invalid("We couldn’t match this website to the selected startup.")
    old = _previous(site.organization_id)
    if article_id in old or (scope == "all" and any(row.get("sourceVerified") is not True for row in old.values())):
        raise invalid("Check the previous website and its articles before continuing.")
    articles = list(current_articles(site.organization_id).select_for_update().order_by("pk"))
    selected, retained, drafts = [], [], []
    from workflow_runs.models import ContentFactoryRun
    sources = {row.source_run_id for row in articles
               if row.publish_status in PUBLISHED or (scope == "withdraw" and str(row.pk) == article_id)}
    if sources:
        saved = set(ContentFactoryRun.objects.filter(organization=site.organization,
            run_id__in=sources).exclude(status__in=["cancelled", "denied"]).values_list("run_id", flat=True))
        if not all(sources) or saved != sources:
            raise invalid("We couldn’t verify every original saved article. Nothing has been removed.")
    if scope == "withdraw":
        proposal = next((a for a in articles if str(a.pk) == article_id and a.publish_status == "pr_open"), None)
        if not proposal or not proposal.pr_url or sum(a.pr_url == proposal.pr_url for a in articles) != 1:
            raise invalid("This proposed change is shared or no longer open.")
        return {"selected": [{"id": article_id, "title": proposal.title, "url": proposal.pr_url,
                              "sourceRunId": proposal.source_run_id,
                              "content_path": safe_repository_path(proposal.content_path, allow_empty=True)}], "draft_count": 0}
    for article in articles:
        if article.publish_status == ArticlePublishStatus.PR_OPEN:
            raise invalid("Finish or withdraw the open article change before removing articles.")
        if article.publish_status not in PUBLISHED:
            if article.on_main_verified_at or article.live_verified_at or article.pr_merged_at:
                raise invalid("An article’s publication status needs to be checked first.")
            drafts.append(str(article.pk))
            continue
        entry = _entry(article, site)
        if not entry["run_id"] or not entry["sourceRunId"]:
            raise invalid("An article’s original saved copy needs to be verified first.")
        (selected if scope == "all" or entry["id"] == article_id else retained).append(entry)
    if scope == "article" and len(selected) != 1:
        raise invalid("This article is no longer published here.")
    directory = _directory(site, config)
    setup_runs = set()
    for run, files in site.repository_mutations.exclude(run_id="").values_list("run_id", "files"):
        if any(f.get("kind") in {"setup_scaffolding", "integration_config", "setup_route"} for f in files):
            setup_runs.add(run)
    if len(setup_runs) > 1 and scope == "all":
        raise invalid("Several versions of the articles page need review before removal.")
    setup = next(iter(sorted(setup_runs)), "") or (selected[0]["run_id"] if selected else "")
    if not setup:
        raise invalid("We couldn’t verify who created the articles page.")
    return {"selected": selected, "retained": retained, "draft_count": len(drafts), "draft_ids": drafts,
            "directory_path": directory, "setup_run_id": setup,
            "scheduled": {"publishing": config.auto_publish, "discovery": config.daily_discovery_enabled}}


def selection(inventory):
    fields = ("id", "run_id", "content_path", "paths", "analytics_id")
    return {key: [{field: row[field] for field in fields} for row in sorted(inventory[source], key=lambda x: x["id"])]
            for key, source in (("articles", "selected"), ("keep_articles", "retained"))}


def _preview(value):
    prefix = "data:image/png;base64,"
    if isinstance(value, str) and value.startswith(prefix) and len(value) < 3_000_000:
        try:
            image = base64.b64decode(value[len(prefix):], validate=True)
            if image.startswith(b"\x89PNG\r\n\x1a\n") and len(image) > 32:
                return value
        except (ValueError, binascii.Error):
            pass
    raise invalid("We couldn’t render the result safely. Nothing has been removed.")


def validate_plan(result, inventory, scope):
    """Never permit a missing preview, a partial change set or unprovable routes."""
    if (not isinstance(result, dict) or result.get("schema_version") != 3
            or not SHA_PATTERN.fullmatch(str(result.get("base_sha") or ""))
            or not DIGEST.fullmatch(str(result.get("plan_digest") or ""))
            or not SHA_PATTERN.fullmatch(str(result.get("expected_tree_sha") or ""))
            or not result.get("changes") or result.get("conflicts") or result.get("blockers")
            or result.get("preview_verified") is not True or type(result.get("remove_page")) is not bool
            or (scope != "all" and result["remove_page"])):
        raise invalid("We couldn’t verify every change. Nothing has been removed.")
    paths = {}
    for route in result.get("verification_routes") or []:
        path, status = public_path(route["path"]), route["expected_status"]
        if path in paths or status not in {200, 404}:
            raise invalid()
        paths[path] = status
    directory = inventory["directory_path"]
    expected = {"/": 200, directory: 404 if result["remove_page"] else 200}
    canonical = {"/", directory.rstrip("/")}
    for key, status in (("selected", 404), ("retained", 200)):
        for article in inventory[key]:
            for path in article["paths"]:
                if path.rstrip("/") in canonical:
                    raise invalid()
                canonical.add(path.rstrip("/"))
                expected[path] = status
    if paths != expected:
        raise invalid("We can’t check every affected page after removal.")
    preview = {key: _preview(result["preview"][key]) for key in ("desktop", "mobile")}
    return {"source_sha": result["base_sha"], "expected_tree_sha": result["expected_tree_sha"], "plan_digest": result["plan_digest"],
            "remove_page": result["remove_page"], "routes": {"/": 200, **paths}, "preview": preview,
            "workflow_paths": [entry["path"] for entry in result["changes"]
                               if entry["path"].startswith(".github/workflows/")]}
