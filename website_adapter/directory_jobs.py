"""Server-owned proposal lineage, publication authority and worker evidence.

The queue owns locks. Functions called from a worker lease must never acquire a
parent organisation lock after a website/job lock or trust a worker's approval.
"""
from __future__ import annotations

from uuid import uuid4

from django.conf import settings
from django.utils import timezone

from .directory_contract import CAPABILITY, PRIVATE, confirmed_targets, corroborated, digest, verified
from .models import WebsiteChange, WebsiteJob, WebsiteSetup


def enrolled(connection):
    """Pilot sites can adopt independently. The global flag is for completed rollout."""
    return settings.ARTICLES_DIRECTORY_V1_ENABLED or str(connection.organization_id) in settings.ARTICLES_DIRECTORY_ORGANIZATIONS


def protected(record):
    return bool(record and (PRIVATE in record.facts or settings.ARTICLES_DIRECTORY_V1_ENABLED
                           or settings.ARTICLES_DIRECTORY_ORGANIZATIONS and enrolled(record.connection)))


def state(record):
    return record.facts.get(PRIVATE, {}) if record else {}


def verified_here(record, connection):
    """An earlier release remains historical after a transfer, revocation or address change."""
    release = state(record).get("release", {})
    return (release.get("state") == "verified" and connection.state == connection.State.CONNECTED
            and release.get("targetRevision") == target(connection))


def visible(website, row):
    """Branch presence and unscoped historical timestamps do not prove current visibility."""
    return (not protected(website.record) or bool(website.connection.state == website.connection.State.CONNECTED
            and row.landed.get("seen_live_at") and row.landed.get("directory_verified")
            and row.landed.get("directory_target") == target(website.connection)))


def manager(user, organization, company_id):
    """Recheck the same company and ownership boundaries as the Website endpoint."""
    from founder_tools import membership
    from founder_tools.services import user_may_use_organization

    return bool(company_id and membership.companies_for_user(user).filter(pk=company_id, organization=organization).exists()
                and user_may_use_organization(user, organization))


def current_decision(decision, organization):
    """A different eligible manager can take over by reviewing the retained evidence."""
    from core.models import User

    if not decision.get("by") or not decision.get("company"):
        return False
    actor = User.objects.filter(pk=decision["by"], is_active=True).first()
    return actor is not None and manager(actor, organization, decision["company"])


def confirmed(data, proposal, rev, organization):
    """A deployment confirmation is for just one rechecked set of observations."""
    decision = data.get("confirmed", {})
    info = proposal.get("comparison", {})
    return (data.get("rechecked") is True and decision.get("revision") == rev and decision.get("evidence") == digest(info)
            and corroborated(info, proposal.get("destination", {})) and current_decision(decision, organization))


def recognised(connection, record, proposal, rev):
    """Whether a manager told us that this is their website, where the pictures alone could not. They are asked once: their
    answer on the Website screen counts for the design beside it too."""
    from . import authority, destination

    if confirmed(state(record), proposal, rev, connection.organization):
        return True
    return bool(authority.protected(connection) and corroborated(proposal.get("comparison", {}), proposal.get("destination", {}))
                and destination.review(connection, record)["confirmed"])


def save(record, data):
    record.facts = {**record.facts, PRIVATE: data}
    record.save(update_fields=["facts", "updated_at"])


def restart(record, connection):
    """A new incarnation even when an admin reset the method counter."""
    if not (enrolled(connection) or protected(record)):
        return {}
    old = state(record)
    history = old.get("history", [])
    if old.get("job"):
        history = [*history, {key: old[key] for key in ("job", "accepted", "confirmed", "release") if key in old}]
    return {PRIVATE: {"generation": uuid4().hex, "receipts": old.get("receipts", [])[-64:], "history": history[-12:],
                      **({"lastVerified": old["lastVerified"]} if old.get("lastVerified") else {})}}


def is_design(request):
    """The original design contract predates the GitHub comparison opt-in."""
    plan = request.get(CAPABILITY)
    return isinstance(plan, dict) and (plan.get("githubV1") is not True or plan.get("directoryV1") is True)


def target(connection):
    from . import authority
    if authority.protected(connection):
        return authority.revision(connection)
    return digest([str(connection.pk), connection.organization_id, connection.generation, connection.configuration_version,
                   connection.repository_id, connection.github_repo, connection.branch, connection.app_root,
                   connection.site_url or connection.organization.domain, connection.installation_id])


def setup_row(rows, proposal):
    return next((row for row in rows if row.kind == WebsiteChange.SETUP and str(row.pk) == proposal.get("setupId")), None)


def revision(connection, record, rows, proposal):
    """Only mutable design inputs. Private URLs and changes of branch head alone are excluded."""
    row = setup_row(rows, proposal)
    made = row.made if row else {}
    design = {key: proposal.get(key) for key in ("kind", "destination", "candidates", "effects", "changes_code",
                                                "requires_review", "methodDigest", "setupId", "setupDigest", "setupPaths",
                                                "sampleDigest", "layoutDigest", "emptyMessage", "emptyRendition",
                                                "navigation", "discovery")}
    facts = {k: record.facts.get(k) for k in ("address", "articles_at", "article_address", "folder", "host")}
    facts["buildFolder"] = (record.facts.get("build") or {}).get("folder")
    comparison = proposal.get("comparison") or {}
    if comparison.get("state") != "match":
        design["comparison"] = comparison
    return digest([target(connection), state(record).get("generation"), facts, record.method, design,
                   made.get("files"), made.get("addresses"), row.on_top_of if row else []])


def proposal_job(connection, record):
    key = state(record).get("job")
    if not key:
        return None
    return WebsiteJob.objects.filter(pk=key, connection=connection, kind=WebsiteJob.CONNECT).defer("saved").first()


def current(website):
    job = proposal_job(website.connection, website.record)
    proposal = (job.result.get("directory") if job else None) or {}
    rev = revision(website.connection, website.record, website.rows, proposal)
    if proposal and state(website.record).get("revision") != rev:
        return job, {}, rev
    if proposal:
        # The worker knows only the preparation nonce until the design exists.
        # Bind all subsequent checks and delivery to the server-derived revision.
        proposal = {**proposal, "preparationRevision": proposal["revision"], "revision": rev, "previews": [{**p, "revision": rev} for p in proposal.get("previews", [])]}
    return job, proposal, rev


def envelope(connection, rev, action, **fields):
    from . import authority, destination
    if authority.protected(connection):
        return {**destination.scope(connection, action, rev), "directoryV1": True, **fields}
    return {"connectionId": str(connection.pk), "organizationId": str(connection.organization_id),
            "repositoryId": str(connection.repository_id or ""), "generation": connection.generation,
            "targetRevision": target(connection), "revision": rev, "action": action, **fields}


def prepare(connection, request):
    record = WebsiteSetup.objects.filter(pk=connection.pk).only("facts").first()
    if protected(record) and CAPABILITY not in request:
        request[CAPABILITY] = envelope(connection, state(record).get("generation", target(connection)), "prepare")
    return request


def seal(request, about, user_id):
    """Bind even ordinary packages and the exact presser, separate from the editorial review."""
    return digest([request[CAPABILITY], request.get("articles"), request.get("setup"), request.get("live"), request.get("pressed"), sorted(about), user_id])


def blocked(record, kind):
    return kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK, WebsiteJob.PUBLISH) and protected(record)


def valid_target(job, connection, record):
    plan = job.request.get(CAPABILITY)
    if not plan:
        return not blocked(record, job.kind)
    if not is_design(job.request):
        return False
    if not (record and connection.state == connection.State.CONNECTED and plan.get("targetRevision") == target(connection)):
        return False
    data = state(record)
    if job.kind == WebsiteJob.CONNECT:
        return data.get("pending") == str(job.pk)
    if job.kind == WebsiteJob.CHECK and not plan.get("proposal"):
        return plan.get("action") == "inspect"
    return (not data.get("pending") and plan["revision"] == data.get("revision")
            and (job.kind != WebsiteJob.PUBLISH or data.get("release", {}).get("job") == str(job.pk)))


def sent(job):
    """The provider checkpoint survives a worker exit after creating a branch or PR."""
    return (((job.saved.get("sender") or {}).get("there") or {}).get("sent") or {})


def can_reconcile(job, connection, record):
    """Only the original sealed publication may look up an already submitted change."""
    from . import publishing

    request = job.request
    plan = request.get(CAPABILITY) or {}
    return (job.kind == WebsiteJob.PUBLISH and plan.get("action") == "publish" and bool(sent(job).get("head"))
            and valid_target(job, connection, record) and publishing.connection_of(connection.organization) == connection
            and request.get(PRIVATE) == seal(request, job.about, job.asked_by_id)
            and plan.get("releaseId") == state(record).get("release", {}).get("releaseId"))


def allowed(job, connection, record, rows):
    """Re-evaluate at claim and before *every* provider mutation, including resumed jobs."""
    from . import presentation, publishing, queue
    from founder_tools.startup_team import current_publisher

    if not valid_target(job, connection, record):
        return False
    plan = job.request.get(CAPABILITY)
    if not plan:
        return True
    if publishing.connection_of(connection.organization) != connection:
        return False
    if job.kind == WebsiteJob.CHECK and plan.get("proposal"):
        return (plan["revision"] == revision(connection, record, rows, plan["proposal"])
                and plan.get("baseRelease") == state(record).get("lastVerified", {}).get("releaseId"))
    if job.kind != WebsiteJob.PUBLISH:
        return True
    request, data = job.request, state(record)
    if (not job.asked_by_id or not current_publisher(job.asked_by, connection.organization)
            or request.get(PRIVATE) != seal(request, job.about, job.asked_by_id)
            or plan.get("releaseId") != (data.get("release") or {}).get("releaseId")):
        return False
    if plan.get("verifyOnly"):
        return queue.THERE_AGAIN in job.about and request.get("there_again") is True and data["release"].get("landed") is True
    if settings.ARTICLES_DIRECTORY_WRITES_PAUSED or queue.THERE_AGAIN in job.about:
        return False
    accepted = data.get("accepted", {})
    if (not plan.get("reviewed") or data.get("pending") or accepted.get("acceptedRevision") != plan["revision"]
            or not current_decision(accepted, connection.organization)
            or (plan["proposal"].get("comparison", {}).get("state") != "match"
                and not recognised(connection, record, plan["proposal"], plan["revision"]))
            or plan["revision"] != revision(connection, record, rows, plan["proposal"])):
        return False
    intent, packages, page = plan["intent"], request["articles"], request["setup"]
    if bool(page) != (intent in ("with_article", "empty")) or page != plan.get("articlesPage", ""):
        return False
    row = setup_row(rows, plan["proposal"])
    if not row or row.state not in (WebsiteChange.WAITING, WebsiteChange.PUBLISHING, WebsiteChange.LIVE):
        return False
    if (page and page != str(row.pk) or row.made.get("digest") != plan["proposal"].get("setupDigest")
            or digest(record.method) != plan["proposal"].get("methodDigest")):
        return False
    if any(item.kind == WebsiteChange.SETUP and item.state in (WebsiteChange.WAITING, WebsiteChange.PUBLISHING)
           and str(item.pk) != page for item in rows):
        return False
    names = [queue.of_setup(page)] if page else []
    if intent == "empty":
        return (settings.ARTICLES_DIRECTORY_EMPTY_ENABLED and not packages and plan["proposal"]["kind"] == "new"
                and names == job.about)
    if len(packages) != 1 or intent not in ("article", "with_article"):
        return False
    package, check = packages[0], plan["checked"]
    names.append(queue.of_article(check["articleId"], check["version"]))
    if sorted(names) != sorted(job.about) or check["day"] != package["date"] or check["version"] != package["version"]:
        return False
    written = publishing._written()
    article = next(iter(written.of(connection.organization).filter(pk__in=[check["articleId"]])), None) if written else None
    entry = next((r for r in rows if str(r.pk) == check.get("entry")), None)
    if (not entry or entry.state not in (WebsiteChange.WAITING, WebsiteChange.PUBLISHING, WebsiteChange.LIVE)
            or entry.article_id != check["articleId"] or entry.article_version != check["version"]
            or entry.made.get("date") != check["day"] or entry.made.get("digest") != check.get("articleDigest")
            or [f["path"] for f in entry.made.get("files", [])] != check.get("articlePaths")
            or entry.on_top_of != ([page] if page else [])):
        return False
    return (article is not None and not written.not_ready(article)
            and {**written.package_of(article), "date": check["day"]} == package
            and presentation.matches(package, connection, record))


def enqueue_connect(job):
    """Register the single active attempt so a superseded callback cannot become current."""
    record = WebsiteSetup.objects.select_for_update().only("facts").get(pk=job.connection_id)
    data = state(record)
    if not data:
        data = restart(record, job.connection)[PRIVATE]
    save(record, {**data, "pending": str(job.pk)})


def prepared(job):
    """Commit the proposal reference only after its setup and changes are stored atomically."""
    record = WebsiteSetup.objects.select_for_update().defer("look").get(pk=job.connection_id)
    data = state(record)
    if data.get("pending") != str(job.pk) or job.state in (WebsiteJob.QUEUED, WebsiteJob.WORKING):
        return
    proposal = job.result.get("directory") or {}
    if not proposal and job.state not in (WebsiteJob.DONE, WebsiteJob.CANCELLED):
        return
    data.pop("pending", None)
    rows = WebsiteChange.objects.filter(connection_id=job.connection_id, kind=WebsiteChange.SETUP).defer("contents", "checked")
    connection = type(job.connection).objects.select_related("organization").get(pk=job.connection_id)
    if proposal and not matches_job(job, proposal):
        from .changes import NotAllowed
        raise NotAllowed("The proposed Articles design is for another website or preparation")
    rev = revision(connection, record, rows, proposal)
    if rev != data.get("revision") and data.get("job"):
        old = {key: data[key] for key in ("job", "accepted", "confirmed", "release") if key in data}
        data["history"] = [*data.get("history", []), old][-12:]
        data.pop("release", None)
    if rev != data.get("revision") or proposal.get("comparison", {}).get("state") != "match":
        data.pop("accepted", None)
        data.pop("confirmed", None)
    data.update(job=str(job.pk), revision=rev, targetRevision=target(connection), rechecked=job.request[CAPABILITY]["action"] == "recheck")
    save(record, data)


def matches_job(job, result):
    """An answer must identify this lease's website and preparation."""
    plan = job.request[CAPABILITY]
    return result.get("jobId") == str(job.pk) and all(result.get(k) == plan[k] for k in (
        "revision", "generation", "connectionId", "organizationId", "repositoryId", "targetRevision"))


def observed(job):
    """Only the server promotes entries from branch presence to visitor verification."""
    from . import changes, queue

    plan = job.request[CAPABILITY]
    record = WebsiteSetup.objects.select_for_update().only("facts").get(pk=job.connection_id)
    data = state(record)
    past = data.get("release", {})
    if (past.get("releaseId") != plan["releaseId"] or data.get("revision") != plan["revision"]
            or past.get("job") != str(job.pk)):
        return
    result = job.result.get("directory") or {}
    report = (result.get("release") or {}) if matches_job(job, result) else {}
    rows = changes.what_is_on(WebsiteChange.objects.filter(connection_id=job.connection_id).defer("contents", "checked"))
    design = plan["proposal"]
    page = setup_row(rows, design)
    checked = plan.get("checked") or {}
    entry = next((r for r in rows if str(r.pk) == checked.get("entry")), None)
    landed = bool(page and page.made.get("digest") == design["setupDigest"]
                  and (plan["intent"] == "article" or page.landed.get("commit")) and
                  (plan["intent"] == "empty" or entry and entry.article_id == plan["articleId"]
                   and entry.landed.get("commit") and entry.article_version == plan["version"]
                   and entry.made.get("digest") == checked["articleDigest"]))
    now = timezone.now()
    package = next(iter(job.request["articles"]), None)
    if (landed and job.state == WebsiteJob.DONE and job.result.get("opened") is not False
            and verified(plan, report, job.created_at, now, package=package)):
        status = "verified"
        for row in [page, entry] if entry else [page]:
            address = design["destination"]["list"] if row == page else checked["articleUrl"]
            row.landed = {**row.landed, "address": address, "seen_live_at": now.isoformat(),
                          "directory_verified": plan["releaseId"], "directory_target": plan["targetRevision"]}
            row.save(update_fields=["landed", "updated_at"])
        if past.get("state") != "verified":
            from content_factory.founder_funnel_events import directory_event
            directory_event(job.connection.organization_id, "articles_page_verified")
    elif job.state == WebsiteJob.CANCELLED or job.state == WebsiteJob.NEEDS_US:
        status = "failed"
    elif job.state == WebsiteJob.NEEDS_FOUNDER:
        status = "awaiting_github" if "github" in job.problem else "awaiting_host"
    elif landed:
        status = "partial" if report.get("targets") else "checking"
    else:
        status = "failed" if job.state in queue.ENDED else "queued"
    link = job.link or job.result.get("pull_request") or job.result.get("closed_on_github") or sent(job).get("link") or past.get("link", "")
    release = {**past, "state": status, "job": str(job.pk), "landed": landed, "link": link, "problem": job.problem}
    if report and report.get("releaseId") == plan["releaseId"] and report.get("intent") == plan["intent"]:
        release["reportJob"] = str(job.pk)
        # Bind partial visibility to this observation. Never trust the worker's
        # positive label alone when a different target blocked the full release.
        release["confirmedTargets"] = []
        if status == "partial" and job.result.get("opened") is not False:
            proofs = confirmed_targets(plan, report, job.created_at, now, package=package)
            release["confirmedTargets"] = [proof for proof in proofs if proof]
    if status == "verified":
        data["lastVerified"] = {"releaseId": plan["releaseId"], "revision": plan["revision"],
                                "url": plan["proposal"]["destination"]["list"], "at": now.isoformat()}
    save(record, {**data, "release": release})


def withdrawn(connection_id):
    """Retire a release whose page or reviewed article has been removed from the branch."""
    from .changes import what_is_on

    record = WebsiteSetup.objects.select_for_update().only("facts").filter(pk=connection_id).first()
    data = state(record)
    release = data.get("release", {})
    if not release.get("landed"):
        return
    original = WebsiteJob.objects.filter(connection_id=connection_id, pk=release["original"]).only("request").first()
    if not original:
        return
    plan = original.request[CAPABILITY]
    needed = {plan["proposal"]["setupId"]}
    if plan.get("checked"):
        needed.add(plan["checked"]["entry"])
    live = what_is_on(WebsiteChange.objects.filter(connection_id=connection_id).defer("contents", "checked"))
    if needed.issubset({str(row.pk) for row in live}):
        return
    replacement = restart(record, record.connection)[PRIVATE]
    replacement.pop("lastVerified", None)
    save(record, replacement)
