"""A viewer-specific, opt-in projection of the website setup journey."""
import re

from content_factory.website_models import WebsiteConnection
from integrations.services.github_installations import user_github_installations
from integrations.services.github_owner_requests import owner_link

from . import authority, destination, directory, directory_page, files, publishing, trips
from .models import WebsiteJob
from .state import last_connect

_LOST = ("state_expired", "cancelled", "startup_changed", "authorization_failed")


def _next(screen, trip, site, evidence, installed, problem):
    phase, reason = trip.get("phase"), trip.get("callbackReason")
    if not screen["canChange"]:
        return "restricted", "read_only", "manager", None
    if screen["state"] == "leaving":
        return "granted", "leaving", "founder", "open_leaving"
    if phase == "waiting_owner":
        return "waiting_owner", "idle", "github_owner", "refresh_access"
    if phase == trips.ON_THEIR_WAY:
        return "on_their_way", "idle", "founder", "refresh_access"
    if reason in _LOST and (not site or site.state != WebsiteConnection.State.CONNECTED):
        return reason, "idle", "founder", "restart"
    if phase == "choose_project":
        return "granted", "choose_project", "founder", "select"
    if reason == "unavailable" and trips.can_refresh(trip):
        return "partial", "choose_project", "provider", "refresh_access"
    if reason in ("repository_access", "no_repo", "owned_elsewhere"):
        return "needs_sign_in", "choose_project", "founder", "sign_in"
    if site and (site.state == WebsiteConnection.State.REVOKED or problem == "reconnect_github"):
        return "revoked", "attention", "founder", "reconnect_github"
    if not site or site.state == WebsiteConnection.State.DISCONNECTED:
        return ("needs_sign_in", "idle", "founder", "sign_in") if installed else ("none", "idle", "founder", "connect")
    if evidence.get("comparison", {}).get("reason") == "address_changed":
        return "granted", "attention", "founder", "correct"
    if screen.get("choices"):
        return "granted", "choose_folder", "founder", "correct"
    if problem in ("host_takes_nothing", "outside_system", "needs_setting", "site_does_not_build", "host_refused"):
        return "granted", "attention", "developer", None
    if problem in ("needs_a_person", "host_could_not_build"):
        return "granted", "attention", "mlai", None
    if problem in ("no_public_site", "choose_website"):
        return "granted", "attention", "founder", "correct"
    if problem == "our_machine":
        return "granted", "attention", "mlai", "recheck"
    if screen["state"] == "getting_ready":
        return "granted", "preparing", "mlai", "view_progress"
    if site.state == WebsiteConnection.State.PAUSED:
        return "granted", "attention", "founder", "view_progress"
    if screen["state"] == "ready":
        return "granted", "prepared", "founder", "open_directory"
    if screen["state"] in ("we_are_on_it", "cannot"):
        return "granted", "attention", "mlai", None
    if not site.capabilities.get("github_user_id"):
        return "needs_sign_in", "attention", "founder", "reconnect_github"
    if evidence.get("canConfirm"):
        return "granted", "attention", "founder", "confirm_destination"
    if evidence.get("comparison", {}).get("state") == "differs":
        return "granted", "attention", "founder", "correct"
    return "granted", "attention", "founder", "recheck"


def _images(setup, job):
    """Only expose captures owned by this connection and this completed check."""
    if not job or job.state != WebsiteJob.DONE:
        return {}
    source = setup.facts.get("destination") or {}
    if str(source.get("job_id")) != str(job.pk):
        return {}
    views = ((setup.facts.get("comparison") or {}).get("current") or {}).get("views") or []
    result = {}
    for view in views:
        if not isinstance(view, dict) or view.get("state") != "available" or view.get("width") not in (390, 1280):
            continue
        field = {"built_home": "builtUrl", "public_home": "publicUrl"}.get(view.get("target"))
        if not field or (field in result and view["width"] != 1280):
            continue
        checksum = str(view.get("sha256"))
        if not re.fullmatch("[a-f0-9]{64}", checksum) or type(source.get("attempt")) is not int:
            continue
        name = f"current-{view['target'].replace('_', '-')}-{view['width']}-{source['attempt']}-{checksum[:16]}.jpg"
        if view.get("address") != files.folder_of(job) + name:
            continue
        links = files.shown([{"address": view["address"], "page": "/", "width": view["width"]}])
        if links:
            result[field] = links[0]["link"]
    return result


def _without_a_page(organization, user, website, evidence):
    """``phase`` and ``action`` after a preparation that ended without an articles page. Nothing of ours is there to compare yet, and
    an app opens the page only after a comparison: it stood at "We need help checking your site" with nothing to press. So this half
    asks for the same press as the articles page, or passes on how far that one got, for a founder who has to choose a list."""
    page = directory.read(organization, user, None, website=website, summary=True)
    if page and page["progress"]["phase"] != "needs_us":
        if page["review"]["state"] == "superseded":
            return "attention", "recheck"
        if page["comparison"]["state"] == "match":
            evidence["comparison"].update(state="match", reason="matching_content")
    return "prepared", "open_directory"


def extend(screen, organization, user, company_id, *, website=None, article=None):
    website = website or publishing.Website(organization, older=True)
    site = website.connection
    may = screen["canChange"]
    trip = trips.current(organization, user, company_id) if may else {}
    target = authority.revision(site, organization)
    public = authority.public_url(organization)
    active = site and site.state != WebsiteConnection.State.DISCONNECTED
    setup = website.record if active else None
    evidence = {}
    problem = website.job.problem if may and website.job else ""
    if setup and may:
        evidence = destination.review(site, setup, target)
        job = last_connect(site)
        if job:
            evidence["progress"] = {"updatedAt": job.updated_at.isoformat(), "startedAt": job.created_at.isoformat()}
        if evidence["comparison"]["checkedAt"] and site.state == WebsiteConnection.State.CONNECTED:
            evidence["current"] = _images(setup, job)
        listing = setup.facts.get("articles_at")
        if isinstance(listing, str) and listing and not listing.startswith("//"):
            base = evidence["destination"]["resolved"]
            if base and listing.startswith("/"):
                evidence["destination"]["list"] = directory_page.url_at(base, listing)
        if isinstance(setup.facts.get("older_proposals"), list):
            evidence["olderProposals"] = len(setup.facts["older_proposals"])
    installed = may and not active and bool(user_github_installations(user))
    if (may and active and site.state == WebsiteConnection.State.CONNECTED and not authority.address_changed(site)
            and not destination.fresh_grant(site)):
        problem = "reconnect_github"
    access, phase, actor, action = _next(screen, trip, site, evidence, installed, problem)
    if action == "open_directory" and not setup.method_version:
        phase, action = _without_a_page(organization, user, website, evidence)
    if not trips.can_refresh(trip) and action == "refresh_access":
        action = "sign_in"
    if may and not public and (not active or action == "correct"):
        action = "address"
    if not authority.enabled() and action not in ("open_leaving", "refresh_access"):
        action, phase = None, "read_only"
    can_publish = publishing.may_publish(user, organization)
    can_replace = bool(authority.enabled() and may and active and screen["canStartOver"]
                       and site.state == WebsiteConnection.State.CONNECTED
                       and not any(job.kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE, WebsiteJob.DISCONNECT) for job in website.jobs))
    visible = any(each.get("link") and each.get("page", "").rstrip("/") == str(website.facts.get("articles_at") or "").rstrip("/")
                  for each in (screen.get("found") or {}).get("pictures", []))
    page = directory_page.status(website, may=can_publish, evidence=evidence, visible=visible) if may else None
    if page:
        evidence["pageId"] = page["id"]
        if phase == "prepared":
            screen.update(title=page["title"], words=page["words"])
            if page["state"] in ("queued", "github_review", "hosting", "removing"):
                screen["pollAfterMs"] = 5_000
    if problem in ("needs_setting", "outside_system", "host_takes_nothing", "needs_a_person"):
        screen.update(title={"needs_setting": "Your site needs a setting changed", "needs_a_person": "MLAI needs to check this setup",
                             "outside_system": "Your articles are managed outside GitHub",
                             "host_takes_nothing": "Your host can’t update this site from GitHub"}[problem], button=None, other=None)
    if action == "reconnect_github":
        screen.update(title="Sign in again to restore GitHub access", other=None)
    value = {"version": 1, "targetRevision": target, "attemptId": trip.get("attemptId"),
             "publicUrl": public if evidence.get("comparison", {}).get("reason") == "address_changed"
             else evidence.get("destination", {}).get("requested") or public,
             "lastCheckedAt": trip.get("lastCheckedAt"), "callbackReason": trip.get("callbackReason"),
             "issues": trip.get("issues") or [], "access": access, "phase": phase, "actor": actor, "action": action, "account": trip.get("login"),
             "returnIntent": trips.shown_intent(organization, trip, article) if may else None,
             "canConfirm": bool(action == "confirm_destination" and evidence.get("canConfirm") and destination.fresh_grant(site)),
             "canReplace": can_replace, "canRefresh": trips.can_refresh(trip), "canWithdraw": bool(active and can_publish),
             "canPublish": bool(phase == "prepared" and page and page["canPublish"])}
    if problem:
        value["problem"] = problem
    if evidence:
        evidence["canConfirm"] = value["canConfirm"]
    if page:
        value["pageStatus"] = screen["pageStatus"] = page
    if may and active:
        if not value["account"] and site.authorized_by_id == user.pk:
            value["account"] = site.capabilities.get("github_login") or None
        if site.capabilities.get("automatic_match") in ("github_pages", "existing"):
            value["automaticMatch"] = site.capabilities["automatic_match"]
    if active and site.authorized_by_id and site.authorized_by:
        value["managerName"] = site.authorized_by.full_name.strip()
    if trip.get("approval"):
        value["approval"] = {**trip["approval"], "link": owner_link()}
    return {**screen, "githubAccess": value, **({"directory": evidence} if evidence else {})}
