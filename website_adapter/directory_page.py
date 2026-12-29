"""Publication evidence for the articles list, shared by Website, Connections and drafts."""
from __future__ import annotations

from urllib.parse import urlsplit
from uuid import UUID

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import destination, files, presentation, queue, shown
from .models import WebsiteChange, WebsiteJob
from .words import said

CHANGED = "The website changed. Review the updated page before publishing."
MISSING = "We couldn't load the current articles page. Check the private preview again before publishing."
_TITLES = {
    "private": ("Your articles page is private", "Your first article can include this page. The example article stays private."),
    "preview_unavailable": ("Your site is connected. Preview unavailable.", MISSING),
    "existing": ("You already have an articles page", "New articles will appear in this list. No second page will be added."),
    "queued": ("Your change is queued", "We’ll send this change to GitHub. It hasn’t been confirmed on your public site."),
    "github_review": ("A GitHub reviewer needs to approve", "A reviewer needs to approve the request or resolve the checks on GitHub."),
    "hosting": ("Your site is updating", "The change is in your website’s code. We haven’t confirmed what visitors can see yet."),
    "unverified": ("We couldn’t check the public page", "The page is in your code. Check the public address or ask your website manager."),
    "live": ("Your articles page is live", "We verified this page at its public address."),
    "blocked": ("Publishing is paused", "Check your website connection before publishing."),
    "removing": ("Removal is in progress", "Visitors may still see this page until your website updates."),
}


def url_at(site, path):
    """Worker routes are relative to the site's public base, including any shared-host subpath."""
    if (not destination._safe_url(site) or not isinstance(path, str) or not path.startswith("/")
            or path.startswith("//") or "%" in path and any(code in path.lower() for code in ("%2f", "%5c", "%2e"))):
        return ""
    return destination._safe_url(site.rstrip("/") + path)


def current(website):
    return website.setup or next((row for row in reversed(website.on) if row.kind == WebsiteChange.SETUP), None)


def _valid_stamp(value):
    try:
        date = parse_datetime(str(value or ""))
        return bool(date and timezone.is_aware(date) and date <= timezone.now())
    except (ValueError, TypeError, OverflowError):
        return False


def _capture(job, picture, listing):
    if not isinstance(picture, dict):
        return False
    width = picture.get("width")
    return (width in ("phone", "computer", 390, 1280) and isinstance(picture.get("page"), str)
            and picture["page"].rstrip("/") == listing.rstrip("/")
            and picture.get("address") == files.folder_of(job) + f"articles-{width}.jpg")


def captures(connection, setup):
    """Only the listing from the exact completed private run can support a new-page decision."""
    facts = setup.facts
    listing = facts.get("articles_at")
    source = facts.get("destination") or {}
    if not isinstance(listing, str) or not listing or not isinstance(source, dict):
        return []
    try:
        key = UUID(str(source.get("job_id")))
    except ValueError:
        return []
    job = WebsiteJob.objects.filter(pk=key, connection=connection, kind=WebsiteJob.CONNECT, state=WebsiteJob.DONE).only("result", "connection_id").first()
    if not job or job.result.get("articles_at") != listing:
        return []
    return [each for each in job.result.get("pictures") or () if _capture(job, each, listing)]


def stamp(row):
    """The content of the reviewed change, stable when it moves from waiting to publishing."""
    return presentation.method_digest({"id": str(row.pk), "made": row.made})


def reviewable(row, connection, setup, *, signed=False):
    """Pictures of the home page, samples and captures of a superseded setup are insufficient."""
    proof = setup.facts.get(destination.PAGE_PROOF)
    if (not row or not proof or proof != stamp(row) or row.made.get("base_commit") != setup.prepared_commit
            or setup.facts.get("articles_at") not in (row.made.get("addresses") or ())):
        return False
    pictures = captures(connection, setup)
    if not signed:
        return bool(pictures)
    return any(destination._safe_url(str(each.get("link") or "").partition("?")[0]) for each in files.shown(pictures))


def _state(website, row, url, visible):
    removing = website.page_goes or next((job for job in website.jobs if job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT)
                                          and not queue.is_ending(job) and ("setup" in job.about or queue.TAKE_OUT in job.about)), None)
    if removing:
        return "removing", removing
    key = queue.of_setup(row.pk)
    sending = next((job for job in website.publishing() if key in job.about), None)
    if sending:
        if sending.problem == "needs_review_on_github":
            return "github_review", sending
        if sending.problem in ("needs_setting", "reconnect_github", "choose_website", "host_refused",
                               "site_does_not_build", "host_could_not_build", "our_machine", "needs_a_person"):
            return "blocked", sending
        if row.state == WebsiteChange.LIVE or sending.result.get("merged") is True:
            return "hosting", sending
        return "queued", sending
    if website.lists_its_own or not row.made.get("files"):
        return "existing", None
    if row.state == WebsiteChange.LIVE:
        seen = row.landed.get("seen_live_at")
        return ("live" if url and _valid_stamp(seen) and destination._same(row.landed.get("address"), url) else "unverified"), None
    if website.standing["state"] != "ready":
        return "blocked", None
    if visible is False or not url or not reviewable(row, website.connection, website.record, signed=visible is None):
        return "preview_unavailable", None
    return "private", None


def status(website, *, may, evidence=None, visible=None):
    """A publication state is independent of access. A revoked sign-in doesn't take a verified page offline."""
    row = current(website)
    if not row or website.left or not website.record:
        return None
    check = evidence or destination.review(website.connection, website.record)
    listing = website.facts.get("articles_at") or ""
    url = url_at(website.site, listing)
    state, job = _state(website, row, url, visible)
    title, words = _TITLES[state]
    if job and job.problem and state != "github_review":
        words = said(job.problem, host=website.host, link=job.link, off=state == "removing")["words"]
    elif state == "blocked" and website.standing.get("words"):
        words = website.standing["words"]
    allowed = bool(may and url and state in ("private", "existing", "live") and website.standing["state"] == "ready"
                   and check["review"]["state"] == "awaiting_review" and destination.fresh_grant(website.connection))
    value = {"id": str(row.pk), "revision": check["revision"], "url": url, "path": listing,
             "state": state, "title": title, "words": words, "canPublish": allowed,
             "includesPage": website.brings_page and not website.lists_its_own}
    if state == "live":
        value["checkedAt"] = row.landed["seen_live_at"]
    if job:
        value["updatedAt"] = job.updated_at.isoformat()
        if job.problem:
            value["problem"] = job.problem
        link = destination._safe_url(job.link)
        if link and (state != "github_review" or urlsplit(link).hostname == "github.com"):
            value["link"] = link
    return value


def page_controls(value):
    """Keep the existing article control vocabulary. Only independently verified public pages get a live label."""
    state = value["state"]
    button = None
    if state == "private" and value["canPublish"]:
        button = shown.button("Publish page only", "publish")
    elif state in ("live", "existing", "unverified", "hosting"):
        button = shown.view({"live": "View live page", "existing": "View existing page"}.get(state, "Check public page"), value["url"])
    elif value.get("link"):
        button = shown.view("View request on GitHub" if state == "github_review" else "View details", value["link"])
    legacy = {"private": "ready", "live": "live", "existing": "ready", "queued": "publishing",
              "hosting": "publishing", "removing": "removing"}.get(state, "needs_you")
    return {"id": value["id"], "state": legacy, "label": value["title"], "words": value["words"], "button": button, "other": None}


def article_controls(website, articles, value):
    """Surface only tried addresses belonging to the requested draft version."""
    for article, item in articles.items():
        row = next((r for r in reversed(website.rows) if r.article_id == article and r.article_version == item["version"]
                    and r.state in (WebsiteChange.LIVE, WebsiteChange.WAITING, WebsiteChange.PUBLISHING)
                    and (r.state == WebsiteChange.LIVE or r.checked.get("passed") is True)), None)
        paths = row.made.get("addresses") if row else []
        item["url"] = url_at(website.site, paths[0]) if paths else ""
        if row and item["state"] == "live" and (not _valid_stamp(row.landed.get("seen_live_at"))
                                                or not destination._same(row.landed.get("address"), item["url"])):
            item.update(state="needs_you", label="Public page unverified", words="The article is in your code. We couldn’t verify its public page.",
                        button=shown.view("Check public article", item["url"]))
        for field in ("button", "other"):
            button = item[field]
            if not button or button["does"] != "publish":
                continue
            if not item["url"] or not value or not value["canPublish"]:
                item[field] = None
                if value and item["state"] in ("ready", "changed"):
                    item.update(state="needs_you", words=value["words"])
            elif value["includesPage"]:
                item[field] = shown.button("Publish article and page", "publish")
                item["words"] = "This publishes the article and the new articles page. GitHub may require approval."
            else:
                item[field] = shown.button("Publish changes" if item["liveVersion"] else "Publish article", "publish")
