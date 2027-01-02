"""One destination decision for Website, Home, article release and the worker.

Only the server may record a manager's confirmation. Worker results are observations,
never decisions. Connection revisions and directory revisions are deliberately distinct.

A comparison is about a website and its project, not about one commit. Every article that we
publish makes a new commit, and it is still the same website. The worker looks again at what can
have changed before each write (Content Factory's decision 2027-01-01-what-visitors-see).
"""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from content_factory.website_models import WebsiteConnection

from . import authority, presentation
from .directory_contract import same_site
from .models import WebsiteJob, WebsiteSetup

CAPABILITY = "directory_v1"
PRIVATE = "_github_destination"
PAGE_PROOF = "_github_private_page"
BLOCKED = "Check that the website matches the project on GitHub before publishing."
DIFFERS = "These look like different websites. Check the project and address before publishing."
PAUSED = "Publishing is paused. Your website and drafts are unchanged."


def _safe_url(value):
    if not isinstance(value, str) or len(value) > 2000 or any(c.isspace() or c == "\\" for c in value):
        return ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and not parsed.query and not parsed.fragment
                and parsed.netloc.lower() == parsed.hostname and "//" not in parsed.path
                and not {".", ".."}.intersection(parsed.path.split("/"))):
            return value
    except ValueError:
        pass
    return ""


def _same(first, second):
    """An ordinary www makes no other website, as for the worker and for the articles page."""
    return bool(_safe_url(first) and _safe_url(second) and same_site(first, second))


def _record(value):
    return value if isinstance(value, dict) else {}


def revision(connection, setup, target):
    """No expiring links in the review identity, and not the commit that an article check saw last."""
    facts = setup.facts
    comparison = _record(facts.get("comparison"))
    return presentation.method_digest({
        "target": target, "method": setup.method,
        "version": setup.method_version, "destination": facts.get("destination"),
        "page": facts.get(PAGE_PROOF),
        "comparison": {k: comparison.get(k) for k in ("state", "checked_at", "reason", "target_revision", "deployment")},
        "list": facts.get("articles_at"), "build": facts.get("build"), "address": facts.get("address"),
    })


def _fresh(value):
    try:
        at = parse_datetime(str(value))
        return bool(at and timedelta(seconds=-5) <= timezone.now() - at <= timedelta(hours=24))
    except (TypeError, ValueError, OverflowError):
        return False


def _consistent(facts, site):
    """Do not offer release for evidence the worker would refuse to use."""
    requested = site.get("requested")
    build = _record(facts.get("build"))
    redirects = site.get("redirects")
    return (bool(_safe_url(requested)) and isinstance(redirects, list)
            and all(_same(value, requested) for value in (site.get("source"), site.get("resolved"), facts.get("address"), *redirects))
            and site.get("base_path") == (build.get("home") or "/") == (urlsplit(requested).path.rstrip("/") or "/")
            and site.get("folder") == site.get("build_folder") == str(build.get("folder") or "").strip("/")
            and site.get("online_branch") in ("", site.get("branch"))
            and isinstance(site.get("host"), str) and site["host"] in ("", "unknown", facts.get("host")) and site["host"] != "emergent"
            and site.get("repositoryId") == site.get("repository_id"))


def _mapped(check, site):
    proof = _record(check.get("deployment"))
    return (proof.get("verified") is True and proof.get("source") == "github_deployment"
            and check.get("reason") in ("short_page", "weak_overlap")
            and all(site.get(key) is not None and proof.get(key) == site[key] for key in ("repositoryId", "branch", "folder"))
            and _same(proof.get("url"), site.get("resolved")))


def review(connection, setup, target=None):
    """Return only safe, current evidence. A positive mismatch is never overridable."""
    target = target or authority.revision(connection)
    facts = setup.facts if setup else {}
    site, check = _record(facts.get("destination")), _record(facts.get("comparison"))
    moved = authority.address_changed(connection)
    current = bool(not moved and setup and setup.method_version and setup.prepared_commit
                   and target == site.get("target_revision") == check.get("target_revision")
                   and site.get("commit")
                   and str(site.get("repository_id")) == str(connection.repository_id)
                   and site.get("repository") == connection.github_repo and site.get("branch") == connection.branch
                   and _same(site.get("requested"), _requested(connection))
                   and (not facts.get("address") or _same(site.get("resolved"), facts["address"]))
                   and (not _chosen_folder(connection) or site.get("folder") == connection.app_root))
    status = check.get("state") if current else "unknown"
    if status not in ("match", "differs", "unknown"):
        status = "unknown"
    if facts.get("live_differs") is True:
        status = "differs"
    consistent = bool(current and _consistent(facts, site))
    if status == "match" and not (consistent and check.get("checked_at") and check.get("reason") == "matching_content"):
        status = "unknown"
    stamp = revision(connection, setup, target) if setup else ""
    decision = _record(facts.get(PRIVATE))
    mapped = bool(consistent and status == "unknown" and _mapped(check, site))
    confirmed = bool(mapped and decision.get("revision") == stamp and decision.get("by"))
    return {"version": 1, "revision": stamp,
            "comparison": {"state": status, "checkedAt": check.get("checked_at") if current else None,
                           "reason": str(check.get("reason") or "")[:80] if current else ("address_changed" if moved else "recheck_required")},
            "destination": {"requested": _requested(connection), "resolved": _safe_url(site.get("resolved")) if current else "",
                            "repository": connection.github_repo, "repositoryId": str(connection.repository_id or ""),
                            "branch": connection.branch, "folder": site.get("folder") if current else (connection.app_root if _chosen_folder(connection) else None)},
            # Only what we saw today can be confirmed. Once it is, it holds until the website goes elsewhere.
            "canConfirm": mapped and not confirmed and _fresh(check.get("checked_at")), "confirmed": confirmed,
            "review": {"state": "awaiting_review" if confirmed or status == "match" else "destination_pending"}}


def blocker(connection, setup):
    if connection and connection.state == WebsiteConnection.State.PAUSED:
        return PAUSED
    if not connection or not setup:
        return ""
    if authority.protected(connection) and not authority.enabled():
        return PAUSED
    if setup.facts.get("live_differs") is True:
        return DIFFERS
    if not authority.protected(connection) or not setup.method_version:
        return ""
    result = review(connection, setup)
    if result["comparison"]["state"] == "differs":
        return DIFFERS
    return BLOCKED if result["review"]["state"] == "destination_pending" else ""


def confirm(connection, user, expected):
    """The caller holds the startup and connection locks and has checked membership."""
    from .connecting import CantConnect

    setup = WebsiteSetup.objects.select_for_update().filter(pk=connection.pk).first()
    result = review(connection, setup)
    if (not result["canConfirm"] or expected != result["revision"]
            or connection.state != WebsiteConnection.State.CONNECTED):
        raise CantConnect(BLOCKED)
    setup.facts = {**setup.facts, PRIVATE: {"revision": expected, "by": str(user.pk), "at": timezone.now().isoformat()}}
    setup.save(update_fields=["facts", "updated_at"])


def _chosen_folder(connection):
    return bool(connection.app_root or connection.capabilities.get("folder_chosen"))


def _requested(connection):
    from .queue import address_of

    return _safe_url(address_of(connection, None))


def scope(connection, action, directory_revision="", *, confirmed=False):
    return {"targetRevision": authority.revision(connection), "repositoryId": str(connection.repository_id or ""),
            "connectionId": str(connection.pk), "organizationId": str(connection.organization_id),
            "generation": connection.generation, "action": action, "githubV1": True,
            "requested": _requested(connection), "branch": connection.branch,
            "folder": connection.app_root if _chosen_folder(connection) else None, "revision": directory_revision,
            "confirmed": confirmed}


def scoped_request(connection, kind, request):
    from .directory_jobs import is_design
    if is_design(request):
        # The design contract already contains the selected GitHub target. Replacing
        # its plan would drop the reviewed proposal or change a private check.
        return request
    if kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK) and authority.protected(connection):
        action = "prepare" if kind == WebsiteJob.CONNECT else "check"
        return {**request, CAPABILITY: scope(connection, action)}
    return request


def fresh_grant(connection):
    from .inventory import current_grant
    from .publishing import connection_of

    return (connection.state == WebsiteConnection.State.CONNECTED and not authority.address_changed(connection)
            and connection_of(connection.organization) == connection
            and authority.may_manage(connection.organization, connection.authorized_by)
            and bool(connection.capabilities.get("github_login") and connection.capabilities.get("github_user_id"))
            and current_grant(connection.authorized_by, connection.capabilities["github_login"]) is not None)


def eligible(job, connection, setup, *, writing=False):
    """Check lease evidence against live database state. Observation and withdrawal have separate rules."""
    from .publishing import may_publish
    from .queue import THERE_AGAIN

    if job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT):
        return True
    if THERE_AGAIN in job.about:
        return not writing
    if not authority.enabled() or not fresh_grant(connection):
        return False
    binding = job.request.get(CAPABILITY)
    action = {WebsiteJob.CONNECT: "prepare", WebsiteJob.CHECK: "check", WebsiteJob.PUBLISH: "publish"}[job.kind]
    if isinstance(binding, dict) and binding.get("directoryV1") is True:
        # Directory jobs have their own proposal and exact package seals. Keep
        # this independent grant/destination check at lease and token time.
        expected = scope(connection, action)
        if any(binding.get(field) != value for field, value in expected.items()
               if field not in ("action", "revision", "confirmed")):
            return False
        if job.kind != WebsiteJob.PUBLISH:
            return not writing
        if not setup or not setup.method_version:
            return False
        return (not blocker(connection, setup) and may_publish(job.asked_by, connection.organization)
                and binding.get("githubRevision") == revision(connection, setup, expected["targetRevision"]))
    if not isinstance(binding, dict) or binding != scope(connection, action, binding.get("revision", ""),
                                                       confirmed=binding.get("confirmed") is True):
        return False
    if job.kind != WebsiteJob.PUBLISH:
        return not writing
    if not setup or not setup.method_version or not may_publish(job.asked_by, connection.organization):
        return False
    from . import changes, directory_page
    from .models import WebsiteChange

    approved = job.request.get("reviewed_page")
    if not isinstance(approved, dict) or not approved.get("id") or type(approved.get("new")) is not bool:
        return False
    rows = list(WebsiteChange.objects.filter(connection=connection, kind__in=(WebsiteChange.SETUP, WebsiteChange.REMOVAL))
                .defer("contents", "checked").order_by("number"))
    page = next((row for row in reversed(rows) if row.kind == WebsiteChange.SETUP and row.state in (
        WebsiteChange.WAITING, WebsiteChange.PUBLISHING)), None) or next(iter(reversed(changes.what_is_on(rows))), None)
    if not page or approved["id"] != str(page.pk) or approved.get("stamp") != directory_page.stamp(page):
        return False
    if job.request.get("setup") and job.request["setup"] != approved["id"]:
        return False
    if approved.get("new") and (job.request.get("setup") != approved["id"] or not directory_page.reviewable(page, connection, setup)):
        return False
    if not approved.get("new") and not job.request.get("articles"):
        return False
    return (not blocker(connection, setup)
            and binding["confirmed"] == review(connection, setup)["confirmed"]
            and binding["revision"] == revision(connection, setup, binding["targetRevision"]))
