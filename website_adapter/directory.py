"""Articles directory v1. One projection for Website, Publishing and the opt-in journey.

WebsiteSetup.facts contains only references, decisions and bounded request
receipts. A review neither asks for a publication nor starts a paid article.
"""
from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from founder_tools.startup_team import current_publisher

from . import (authority, connecting, destination as github_destination, directory_jobs as jobs, directory_previews as previews, legacy_host, publishing,
               queue, words)
from .changes import is_in_their_code
from .directory_contract import CAPABILITY, PRIVATE, corroborated, digest, exact, public, same_place, same_site, usable
from .models import WebsiteChange, WebsiteJob, WebsiteSetup
from .state import READY

_STALE = "This preview has changed. Refresh the page and review the latest version."
_CONFLICT = "Another website update is in progress. Check its status before publishing again."
_UPDATE = "Update MLAI Chat and review this website before publishing."
_REVIEW = "Open the latest preview and review what will change before publishing."
_HELP = "We need to check the existing changes before we can prepare this site again."
_UNFINISHED = "We couldn't finish your articles page. Check again, and we make it once more. Your website stays as it is."
_LEAVE = "You can leave this page. We'll tell you when it's ready."


def _manager(user, company):
    return jobs.manager(user, company.organization, company.pk)


def _destination(website, proposal):
    c = website.connection
    source = proposal.get("destination", {})
    # Most founders never say which folder it is. Then it is the one that the preparation found.
    chosen = github_destination._chosen_folder(c)
    return {"requested": public(queue.address_of(c, None)), "resolved": public(source.get("resolved")),
            "list": public(source.get("list")), "detailExample": public(source.get("detailExample")),
            "repositoryId": str(c.repository_id or ""), "repository": c.github_repo, "branch": c.branch,
            "folder": (c.app_root or "") if chosen else str(source.get("folder") or ""), "selectionReason": str(source.get("selectionReason") or "")[:600],
            "title": str(source.get("title") or "")[:120]}


def _report(website):
    saved = jobs.state(website.record).get("release", {})
    result = {}
    if saved.get("reportJob"):
        result = WebsiteJob.objects.filter(connection=website.connection, pk=saved["reportJob"]).values_list("result", flat=True).first() or {}
    return (result.get("directory") or {}).get("release") or {}


def _release(website, *, include_title=False):
    data = jobs.state(website.record)
    saved = data.get("release")
    if not saved:
        return {"state": "none", "targets": [], **({"lastVerified": data["lastVerified"]} if data.get("lastVerified") else {})}
    report = _report(website)
    release = {key: saved[key] for key in ("state", "releaseId", "intent", "articles", "problem") if key in saved}
    if include_title and saved.get("original") and saved.get("articles"):
        # A visitor recheck or later edit must not rename the published version.
        original = WebsiteJob.objects.filter(connection=website.connection, kind=WebsiteJob.PUBLISH, pk=saved["original"])
        package = original.values_list("request__articles__0", flat=True).first()
        release["articles"] = [previews.with_title(article, package) for article in saved["articles"]]
    release["targets"] = []
    for item in report.get("targets", []):
        if not public(item.get("url")):
            continue
        target = {key: item[key] for key in ("url", "state", "role", "expected", "expectedVersion", "checkedAt", "canonical", "fresh") if key in item}
        if (target.get("state") == "verified" and release["state"] != "verified"
                and digest(item) not in saved.get("confirmedTargets", [])):
            target["state"] = "unknown"
        release["targets"].append(target)
    if release["state"] == "queued":
        job = next((item for item in website.jobs if str(item.pk) == saved.get("job")), None)
        if job and job.state == WebsiteJob.WORKING:
            release["state"] = "merged" if any(
                row.landed.get("commit") and (queue.of_setup(row.pk) in job.about or queue.of_article(row.article_id, row.article_version) in job.about)
                for row in website.on) else "queued"
    if public(saved.get("link")):
        release["link"] = saved["link"]
    if data.get("lastVerified"):
        release["lastVerified"] = data["lastVerified"]
    return release


def _safe(website, proposal, dest):
    """A no-file reuse still has a separate, current bookkeeping entry."""
    row = jobs.setup_row(website.rows, proposal)
    source = proposal.get("destination") or {}
    if not row or (row != website.setup and row not in website.on):
        return False
    if not (dest["repositoryId"] and dest["branch"] and dest["list"] and dest["resolved"] and website.record.method):
        return False
    if any(str(source.get(field)) != dest[field] for field in ("repositoryId", "branch", "folder", "repository")):
        return False
    if (not same_site(dest["requested"], source.get("requested")) or not same_site(dest["requested"], dest["resolved"])
            or (website.facts.get("build") or {}).get("folder", "") != dest["folder"]
            or source.get("articlePattern") != website.facts.get("article_address")
            or website.facts.get("address") != dest["resolved"] or not website.facts.get("articles_at")
            or dest["resolved"].rstrip("/") + website.facts["articles_at"] != dest["list"]
            or (row == website.setup and proposal.get("changes_code") is not True)
            or (row != website.setup and website.setup)):
        return False
    if proposal.get("blockedStep") or not proposal.get("methodDigest") or not proposal.get("setupDigest"):
        return False
    if (digest(website.record.method) != proposal["methodDigest"] or row.made.get("digest") != proposal["setupDigest"]
            or not proposal.get("preparedCommit") or not proposal.get("comparison", {}).get("checkedAt")):
        return False
    if row == website.setup and not website.brings_page:
        return False
    return website.standing["state"] == READY and proposal.get("kind") in ("new", "existing")


def _status(website, job, review, release, comparison):
    live = next((j for j in website.jobs if j.kind == WebsiteJob.PUBLISH), None)
    pending = next((j for j in website.jobs if j.kind == WebsiteJob.CONNECT and not queue.is_ending(j)), None)
    checking = next((j for j in website.jobs if j.kind == WebsiteJob.CHECK and j.request.get("articles")
                     and not queue.is_ending(j)), None)
    current = live or pending or checking or job
    if not live and not pending and not checking and release.get("releaseId"):
        key = jobs.state(website.record).get("release", {}).get("job")
        current = WebsiteJob.objects.filter(connection=website.connection, pk=key).defer("saved", "request", "result").first() or job
    actor = "publisher" if review == "accepted" else "manager"
    phase = "prepared"
    if pending:
        phase, actor = pending.state, "mlai"
        if pending.problem:
            actor = "manager" if pending.state == WebsiteJob.NEEDS_FOUNDER else "mlai"
        elif timezone.now() - pending.updated_at > timedelta(minutes=20):
            phase = "delayed"
    elif live and release["state"] == "none":
        phase, actor = ("awaiting_host", "publisher") if legacy_host.waiting(live) else ("needs_us", "mlai")
    elif release["state"] not in ("none", "verified"):
        phase = release["state"]
        if current and current.state == WebsiteJob.NEEDS_US:
            actor = "mlai"
        elif phase == "awaiting_host" and release.get("problem") in ("press_publish_at_host", "publish_it_yourself", "host_refused"):
            actor = "publisher"
        else:
            actor = "host" if phase in ("awaiting_host", "checking", "merged") else "publisher"
    elif checking:
        phase, actor = checking.state, "mlai"
    elif review == "destination_pending":
        phase = "resolve_destination"
        if comparison["state"] == "unknown" and not comparison.get("deployment") and jobs.state(website.record).get("rechecked"):
            actor = "mlai"
    elif review in ("decision_needed", "superseded", "preview_unavailable"):
        phase = review
    result = {"jobId": str(current.pk) if current else "", "actor": actor, "phase": phase,
              "updatedAt": (current.updated_at if current else website.record.updated_at).isoformat()}
    if current:
        result["step"] = current.step
        if phase == "awaiting_host" and live and legacy_host.waiting(live):
            result["step"] = words.said(live.problem, host=website.host, link=live.link)["words"]
        if current.not_before:
            result["retryAt"] = current.not_before.isoformat()
        elif current == pending and current.state == WebsiteJob.QUEUED and queue.money_is_spent():
            result.update(phase="delayed", step="Your preview is waiting its turn. You can keep writing.")
            if settings.WEBSITE_ADAPTER_DAILY_USD:
                result["retryAt"] = (timezone.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    return result


def read(organization, user, company, *, only=None, website=None, summary=False, sign=True):
    """Before source selection and outside rollout the existing response stays unchanged."""
    website = website or publishing.Website(organization)
    if not jobs.protected(website.record) or website.left:
        return None
    c, data = website.connection, jobs.state(website.record)
    job, proposal, rev = jobs.current(website)
    pending = next((str(j.pk) for j in website.jobs if j.kind == WebsiteJob.CONNECT
                    and str(j.pk) == data.get("pending") and not queue.is_ending(j)), None)
    if pending:
        proposal = {}
        rev = digest([rev, pending])
    kind = proposal.get("kind", "unresolved")
    destination = _destination(website, proposal)
    info = proposal.get("comparison", {})
    confidence = info.get("state", "unknown")
    confirmed = jobs.recognised(c, website.record, proposal, rev)
    comparison = {"state": confidence, "reason": str(info.get("reason") or "")[:600],
                  "checkedAt": info.get("checkedAt"), "confirmed": confirmed}
    if evidence := info.get("evidence"):
        comparison["evidence"] = {**{key: evidence[key] for key in ("publicLines", "builtLines", "sharedLines", "fallback") if key in evidence},
                                  "source": public(evidence.get("source")),
                                  "redirects": [url for url in evidence.get("redirects", [])[:10] if public(url)]}
    if corroborated(info, destination):
        comparison["deployment"] = {key: info["deployment"][key] for key in ("verified", "repositoryId", "branch", "folder", "url")}
    candidates = [{"id": x["id"], "title": str(x.get("title") or "")[:160], "url": public(x.get("url")),
                   "reason": str(x.get("reason") or "")[:600], "examples": x.get("examples", [x["exampleTitle"]] if x.get("exampleTitle") else [])[:5]}
                  for x in proposal.get("candidates", []) if x.get("id") and public(x.get("url"))]
    effects = {name: [str(value)[:600] for value in (proposal.get("effects") or {}).get(name, [])[:30]]
               for name in ("create", "navigation", "discovery", "preserve")}
    release = _release(website, include_title=sign and not summary)
    if not proposal and not pending and data.get("revision") != rev:
        historical = {"lastVerified": data["lastVerified"]} if data.get("lastVerified") else {}
        if release.get("link") and release["state"] != "verified":
            release = {**release, "state": "failed", "targets": [], **historical}
        else:
            release = {"state": "none", "targets": [], **historical}
    signing = {"user": user, "company": company} if sign and not summary else {}
    proofs = previews.views(job, rev, **signing) if proposal else []
    sample = next((item for item in proofs if item["variant"] == "sample" and usable(item)), None)
    empty = next((item for item in proofs if item["variant"] == "empty" and usable(item)), None)
    accepted = data.get("accepted", {})
    # With something of ours in their code no other page can be chosen: ``decide`` asks the same.
    ours = is_in_their_code(website.rows) or website.older
    choosable = bool(candidates) and not ours and proposal.get("blockedStep") in (None, "select")
    unfinished = bool(proposal) and kind == "unresolved" and not choosable
    if pending:
        status = "preparing"
    elif not proposal or c.state != c.State.CONNECTED:
        status = "superseded"
    elif confidence == "differs":
        status = "destination_pending"
    elif kind == "unresolved":          # Every app shows "Check again" for a page that has to be made once more.
        status = "superseded" if unfinished else "decision_needed"
    elif not (confidence == "match" or confirmed):
        status = "destination_pending"
    elif not _safe(website, proposal, destination) or not sample:
        status = "preview_unavailable"
    elif accepted.get("acceptedRevision") == rev and jobs.current_decision(accepted, organization):
        status = "accepted"
    else:
        status = "awaiting_review"
    review = {"state": status, "required": True}
    if status == "accepted":
        review.update({key: accepted[key] for key in ("acceptedRevision", "previewId", "at")})
    progress = _status(website, job, status, release, comparison)
    # Only a write that nobody finished needs one of us. Older branches of ours at GitHub are reported, and hold nobody up.
    unresolved = any(row.state == WebsiteChange.PUBLISHING for row in website.rows)
    if unresolved and release["state"] in ("none", "verified", "failed"):
        progress.update(phase="needs_us", actor="mlai", step="We need to check an existing change before you can continue.")
    elif status == "superseded" and unfinished and c.state == c.State.CONNECTED:
        progress["words"] = _UNFINISHED
    elif pending and progress["actor"] == "mlai" and settings.MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED:       # ``tell`` keeps that promise.
        progress["words"] = _LEAVE
    if summary:
        return {"version": 1, "revision": rev, "kind": kind, "review": {"state": status},
                "progress": {"phase": progress["phase"], "actor": progress["actor"]}, "release": {"state": release["state"]},
                "comparison": {"state": confidence}, "destination": {"list": destination["list"]}}
    disconnecting = any(job.kind == WebsiteJob.DISCONNECT for job in website.jobs)
    removing = any(job.kind == WebsiteJob.REMOVE for job in website.jobs)
    active = c.state == c.State.CONNECTED and not disconnecting and not removing
    busy = any(j.kind == WebsiteJob.PUBLISH for j in website.jobs)
    incomplete = proposal and release["state"] not in ("none", "verified") and data.get("release", {}).get("landed")
    checking = any(job.kind == WebsiteJob.CHECK and job.request.get("articles") for job in website.jobs)
    # Explain unavailable actions independently of permissions. An owner still
    # manages the site during a pause, and a publisher can still verify it.
    blocker = ""
    if disconnecting:
        blocker = "disconnecting"
    elif removing:
        blocker = "removing"
    elif c.state == c.State.PAUSED:
        blocker = "paused"
    elif not active:
        blocker = "disconnected"
    elif progress["phase"] == "needs_us" or (release["state"] == "failed" and progress["actor"] == "mlai"):
        blocker = "needs_us"
    elif pending and progress["phase"] != WebsiteJob.NEEDS_FOUNDER:
        blocker = "preparing"
    elif incomplete or release["state"] == "checking":
        blocker = "verification"
    elif busy:
        blocker = "publishing"
    elif unresolved:
        blocker = "needs_us"
    elif status == "accepted" and settings.ARTICLES_DIRECTORY_WRITES_PAUSED:
        blocker = "paused"
    elif status == "accepted" and checking:
        blocker = "checking"
    access = {"canManage": _manager(user, company), "canPublish": current_publisher(user, organization), "blocker": blocker}
    available = active and not busy and not pending and not unresolved and not incomplete
    manage = available and access["canManage"]
    publish = available and access["canPublish"]
    signed_in = not authority.protected(c) or github_destination.fresh_grant(c)
    if not signed_in or authority.protected(c) and github_destination.blocker(c, website.record):
        publish = False
        if not blocker:
            access["blocker"] = "needs_us" if signed_in else "disconnected"
    actions = []
    if manage and confidence == "differs":
        actions.append({"action": "correct_source", "navigationOnly": True})
    if manage and confidence != "differs":
        if status == "decision_needed" and choosable:
            actions.append({"action": "select"})
        elif status == "awaiting_review":
            actions.append({"action": "accept", "previewId": sample["previewId"]})
        elif status in ("superseded", "destination_pending"):
            looked_twice = status == "destination_pending" and data.get("rechecked")
            if looked_twice and corroborated(info, destination):
                actions.append({"action": "confirm_destination"})
            else:
                if looked_twice:
                    actions.append({"action": "correct_source", "navigationOnly": True})
                actions.append({"action": "recheck"})       # Their website may be another one by now.
        if status in ("awaiting_review", "preview_unavailable", "accepted"):
            actions.append({"action": "retry_preview"})
            if not ours:
                actions.append({"action": "feedback"})
                if any(not same_place(each["url"], destination["list"]) for each in candidates):
                    actions.append({"action": "select"})
    if status == "accepted":
        for check in previews.checks(website, rev, only):
            proofs.extend(previews.views(check, rev, real=True, **signing))
    previous = data.get("release", {})
    # A host may still be waiting on deployment when writes are paused. A
    # publisher can replace only this already-merged, idle delivery with a
    # visitor check. Do not touch an open PR or a currently running worker.
    idle = all(str(j.pk) == previous.get("job") and j.state != WebsiteJob.WORKING
               and not j.request.get(CAPABILITY, {}).get("verifyOnly") for j in website.jobs if j.kind == WebsiteJob.PUBLISH)
    if (proposal and previous.get("landed") and release["state"] not in ("none", "verified") and idle
            and active and not unresolved and not pending and access["canPublish"]):
        actions.append({"action": "verify", "releaseId": release["releaseId"]})
    elif publish and status == "accepted" and not settings.ARTICLES_DIRECTORY_WRITES_PAUSED:
        if not checking:
            actions.append({"action": "preview_article"})
        page = {"articlesPage": str(website.setup.pk)} if website.brings_page else {}
        for proof in proofs:
            if proof["variant"] != "real" or not usable(proof):
                continue
            article = proof["articles"][0]
            if website.is_live(queue.of_article(article["id"], article["version"])):
                continue
            actions.append({"action": "publish", "intent": "with_article" if page else "article", "previewId": proof["previewId"],
                            "articles": [{"id": article["id"], "version": article["version"]}], "day": article["day"], **page})
        if page and kind == "new" and proposal.get("emptyMessage") and proposal.get("emptyRendition") and not proposal.get("emptyUnavailable") and empty and settings.ARTICLES_DIRECTORY_EMPTY_ENABLED and not any(row.article_id for row in website.on):
            actions.append({"action": "publish", "intent": "empty", "previewId": empty["previewId"], "articles": [], **page})
    return {"version": 1, "revision": rev, "kind": kind, "targetRevision": jobs.target(c), "destination": destination,
            "comparison": comparison, "review": review, "progress": progress, "effects": effects, "previews": proofs,
            "release": release, "candidates": candidates, "access": access, "actions": actions}


def summary_for(organization, user, company):
    """The unsigned journey summary is included before computing the ETag."""
    if organization is None or company is None:
        return None
    return read(organization, user, company, summary=True)


def _begin(website, user, company, body, route):
    if not jobs.protected(website.record) or website.left or website.connection.organization_id != company.organization_id:
        raise publishing.CantPublish(_STALE)
    if not (isinstance(body.get("directoryRevision"), str) and body["directoryRevision"] and body.get("company_id")
            and isinstance(body.get("requestId"), str) and 0 < len(body["requestId"]) <= 128):
        raise publishing.CantPublish(_UPDATE)
    data = jobs.state(website.record)
    request = {"key": digest([str(company.pk), user.pk, body["requestId"]]), "digest": digest([route, body])}
    for receipt in data.get("receipts", ()):
        if receipt["key"] == request["key"]:
            if receipt["digest"] != request["digest"]:
                raise publishing.CantPublish("We already received a different choice. Refresh the page before trying again.")
            return request, receipt["outcome"]
    return request, None


def _remember(record, request, **outcome):
    record.refresh_from_db(fields=["facts"])
    data = jobs.state(record)
    receipts = [*data.get("receipts", []), {**request, "outcome": outcome}][-64:]
    jobs.save(record, {**data, "receipts": receipts})
    return outcome


def look_again(connection, user):
    """"Check again" on the Website screen. A finished articles page stays, and only its pictures and the comparison are made anew:
    that takes minutes and costs nothing (Content Factory's decision 2027-01-01-show-it). False when there is none to keep, or
    when something else goes on there. Then everything is found out from the start, which takes the better part of an hour."""
    website = publishing.Website(connection.organization, locked=True)
    if website.connection != connection or not jobs.protected(website.record):
        return False
    _, proposal, rev = jobs.current(website)
    page = jobs.setup_row(website.rows, proposal)
    if (proposal.get("kind") not in ("new", "existing") or not page or page.state not in (WebsiteChange.WAITING, WebsiteChange.LIVE)
            or any(job.kind not in (WebsiteJob.CONNECT, WebsiteJob.CHECK) for job in website.jobs)):
        return False
    _once_more(website, user, jobs.envelope(connection, rev, "recheck", proposal=proposal))
    return True


def _once_more(website, user, command):
    for other in website.jobs:
        if other.kind == WebsiteJob.CONNECT:
            queue.stop(other)
    connecting._ask(website.connection, user, directory_v1=command)


@transaction.atomic
def decide(organization, user, company, body):
    """Save a private manager decision or request read-only verification."""
    connection = publishing.connection_of(organization)
    if not connection:
        raise publishing.CantPublish(_STALE)
    queue.lock(connection.pk)
    website = publishing.Website(organization, locked=True)
    if website.connection != connection:
        raise publishing.CantPublish(_STALE)
    action = body.get("action")
    if action not in ("select", "feedback", "retry_preview", "recheck", "confirm_destination", "accept", "verify"):
        raise publishing.CantPublish("Choose a website action.", 400)
    allowed = current_publisher(user, organization) if action == "verify" else _manager(user, company)
    if not allowed:
        raise publishing.CantPublish("You no longer have permission to do that.", 403)
    request, previous = _begin(website, user, company, body, "website")
    if previous:
        return previous
    full = read(organization, user, company, only=[], website=website, sign=False)
    rev = full["revision"]
    offered = next((item for item in full["actions"] if item["action"] == action), None)
    if rev != body["directoryRevision"] or not offered:
        raise publishing.CantPublish(_STALE)
    record = website.record
    data = jobs.state(record)
    _, proposal, _ = jobs.current(website)
    now = {"by": user.pk, "company": str(company.pk), "at": timezone.now().isoformat()}
    outcome = {"action": action, "revision": rev, "status": 200}
    if action == "accept":
        if offered["previewId"] != body.get("previewId"):
            raise publishing.CantPublish(_REVIEW)
        data["accepted"] = {**now, "acceptedRevision": rev, "previewId": body["previewId"]}
        jobs.save(record, data)
        from content_factory.founder_funnel_events import directory_event
        directory_event(organization.pk, "directory_accepted")
    elif action == "confirm_destination":
        data["confirmed"] = {**now, "revision": rev, "evidence": digest(proposal["comparison"])}
        jobs.save(record, data)
    elif action == "verify":
        if body.get("releaseId") != offered["releaseId"]:
            raise publishing.CantPublish(_STALE)
        for previous_job in website.jobs:
            if previous_job.kind == WebsiteJob.PUBLISH:
                queue.stop(previous_job)
        original = WebsiteJob.objects.get(connection=connection, pk=data["release"]["original"])
        plan = {**original.request[CAPABILITY], "action": "verify", "verifyOnly": True, "release": _report(website)}
        ask = {"there_again": True, CAPABILITY: plan, "articles": original.request["articles"], "setup": original.request["setup"],
               "live": original.request.get("live", {})}
        names = [queue.THERE_AGAIN, *original.about]
        ask[PRIVATE] = jobs.seal(ask, names, user.pk)
        job = queue.ask(connection, WebsiteJob.PUBLISH, about=names, request=ask, user=user, step="Checking public pages")
        data["release"].update(job=str(job.pk), state="checking")
        jobs.save(record, data)
        outcome.update(status=202, jobId=str(job.pk), releaseId=offered["releaseId"])
    else:
        fields = {"proposal": proposal}
        if action == "select":
            picked = next((each for each in full["candidates"] if each["id"] == body.get("candidateId")), None)
            if not picked or full["review"]["state"] != "decision_needed" and same_place(picked["url"], full["destination"]["list"]):
                raise publishing.CantPublish("Choose one of the offered pages.")
            fields["candidateId"] = body["candidateId"]
        if action == "feedback":
            note = body.get("note")
            if not isinstance(note, str) or not 0 < len(note.strip()) <= 1000:
                raise publishing.CantPublish("Describe the change in up to 1,000 characters.", 400)
            fields["feedback"] = note.strip()
        command = jobs.envelope(connection, rev, action, **fields)
        if action in ("select", "feedback"):
            if connecting.holds_ours(connection):
                raise publishing.CantPublish(_HELP)
            connecting.start_over(connection, user, directory_v1=command, note=fields.get("feedback", ""))
        else:
            _once_more(website, user, command)
        record.refresh_from_db(fields=["facts"])
        outcome.update(status=202, jobId=jobs.state(record)["pending"])
    return _remember(record, request, **outcome)


def publish(website, user, company, body, articles, page, day):
    """Called with articles, connection and jobs locked, before legacy overlap matching."""
    c = website.connection
    if not c or not jobs.protected(website.record):
        raise publishing.CantPublish(_STALE)
    if not current_publisher(user, c.organization):
        raise publishing.CantPublish(publishing.shown.NOT_YOURS, 403)
    request, previous = _begin(website, user, company, body, "publishing")
    if previous:
        return previous
    data = jobs.state(website.record)
    prior = data.get("release", {})
    effect = digest([user.pk, body["directoryRevision"], body.get("intent"), body.get("previewId"), page,
                     [(item["id"], item["version"]) for item in articles], day])
    if prior.get("effect") == effect and prior.get("state") != "failed":
        return _remember(website.record, request, **prior["outcome"])
    if any(job.kind == WebsiteJob.PUBLISH for job in website.jobs):
        raise publishing.CantPublish(_CONFLICT)
    if len(articles) > 1:
        raise publishing.CantPublish(_REVIEW)
    names = [item["id"] for item in articles]
    full = read(c.organization, user, company, only=names, website=website, sign=False)
    if body["directoryRevision"] != full["revision"]:
        raise publishing.CantPublish(_STALE)
    intent, preview = body.get("intent"), body.get("previewId")
    if not any(exact(action, intent=intent, preview=preview, page=page, articles=articles, day=day) for action in full["actions"]):
        raise publishing.CantPublish(_REVIEW)
    packages = publishing._packages(c.organization, articles, day, user=user, website=website)
    _, proposal, rev = jobs.current(website)
    release_id = str(uuid4())
    plan = jobs.envelope(c, rev, "publish", proposal=proposal, previewId=preview, articlesPage=page, intent=intent,
                         confirmed=full["comparison"]["confirmed"], reviewed=True, releaseId=release_id)
    if plan.get("githubV1"):
        from . import destination
        github = destination.review(c, website.record, plan["targetRevision"])
        plan["githubRevision"] = github["revision"]
        plan["confirmed"] = bool(plan["confirmed"] or github["confirmed"])
    if articles:
        check = next((job for job in previews.checks(website, rev, names) if any(
            p["previewId"] == preview for p in previews.views(job, rev, real=True))), None)
        if not check or check.request["articles"] != list(packages.values()):
            raise publishing.CantPublish(_REVIEW)
        plan.update(checked=check.result["directory"], articleId=names[0], version=articles[0]["version"], day=day)
    about = sorted([*packages, *([queue.of_setup(page)] if page else [])])
    ask = {"articles": list(packages.values()), "setup": page, CAPABILITY: plan, "pressed": {"at": timezone.now().isoformat(), "by": user.pk}}
    ask["live"] = website.packages_on(names)
    ask[PRIVATE] = jobs.seal(ask, about, user.pk)
    job = queue.ask(c, WebsiteJob.PUBLISH, user=user, about=about, request=ask)
    outcome = {"status": 202, "jobId": str(job.pk), "releaseId": release_id, "revision": rev, "intent": intent}
    data["release"] = {"original": str(job.pk), "job": str(job.pk), "releaseId": release_id, "intent": intent, "state": "queued",
                       "targetRevision": plan["targetRevision"],
                       "effect": effect, "outcome": outcome, "articles": [{"id": a["id"], "version": a["version"], "day": day} for a in articles]}
    jobs.save(website.record, data)
    return _remember(website.record, request, **outcome)
