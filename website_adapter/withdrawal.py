"""Consent for an exact set of website changes, independent of permission to publish."""
from __future__ import annotations

from content_factory.models import OrganizationContentConfig, ResearchAutomation, ResearchAutomationStatus

from . import authority, changes, presentation
from .models import WebsiteChange, WebsiteJob

CAPABILITY = "withdrawal_v1"
RECEIPT = "_withdrawal_receipt"
CHANGED = "The website or affected pages changed. Review the current list before continuing."


def _rows(on):
    return {str(row.pk): {"article": row.article_id, "version": row.article_version, "kind": row.kind,
                          "made": presentation.method_digest(row.made), "address": row.landed.get("address") or ""}
            for row in on}


def _target(connection, address):
    return {"connectionId": str(connection.pk), "organizationId": str(connection.organization_id),
            "generation": connection.generation, "repositoryId": str(connection.repository_id or ""),
            "repository": connection.github_repo, "branch": connection.branch, "folder": connection.app_root, "address": address}


def effects(connection):
    """Research is affected only if this is still the configured site."""
    config = OrganizationContentConfig.objects.filter(organization_id=connection.organization_id, website_connection=connection)
    return {"daily": config.filter(daily_discovery_enabled=True).exists(),
            "research": config.exists() and ResearchAutomation.objects.filter(
                organization_id=connection.organization_id, status=ResearchAutomationStatus.ACTIVE).exists()}


def _entries(website, rows, titles):
    from . import destination, directory_page, ways_out

    result = []
    for row in rows:
        urls = row.made.get("addresses") or [None]
        for i, path in enumerate(urls):
            url = destination._safe_url(website.address(row)) if i == 0 else directory_page.url_at(website.site, path)
            title = (titles.get(row.article_id) or ways_out._named_by(url)) if row.article_id else "Your articles page"
            result.append({"title": title, "link": url})
    return result


def plan(website, does, what, *, article=""):
    """Bind the connection, action, item, versions, file identities and page URLs. An equal count is insufficient."""
    from . import ways_out

    connection = website.connection
    disconnect = does in (ways_out.KEEP, ways_out.TAKE_OUT)
    keep = does == ways_out.KEEP
    ids = {row.article_id for row in what.articles}
    # An existing list can contain our integration code. Removing those changes must leave their list in place.
    last = not any(row.article_id and row.article_id not in ids for row in website.on)
    allowed = [str(row.pk) for row in website.on if not keep and (row.article_id in ids or
               row.kind == WebsiteChange.SETUP and last and not (website.older and not disconnect))]
    value = {**_target(connection, website.site), "action": does, "article": article, "rows": _rows(website.on),
             "allowed": sorted(allowed), "removePage": bool(what.page), "pages": what.pages,
             "effects": effects(connection) if disconnect else {}}
    return {**value, "scope": presentation.method_digest(value)}


def describe(website, way, what, titles, *, article=""):
    """All consequences are present at the decision, including the final button and items kept."""
    from . import ways_out

    does = way["does"]
    keep = does == ways_out.KEEP
    disconnect = keep or does == ways_out.TAKE_OUT
    page = next((row for row in reversed(website.on) if row.kind == WebsiteChange.SETUP), None)
    retained = list(ways_out.articles_of(website.on).values()) if keep else []
    if page and not what.page:
        retained.append(page)
    links = _entries(website, [*what.articles, *([what.page] if what.page else [])], titles)
    kept = _entries(website, retained, titles)
    count = f"{what.pages} {'page' if what.pages == 1 else 'pages'}"
    decision = plan(website, does, what, article=article)
    if keep:
        label = "Disconnect and keep pages" if kept else "Disconnect website"
        words = "Leave the current files in your code. MLAI stops publishing to this website."
    elif disconnect:
        label = f"Remove {count} and disconnect" if what.pages else "Remove MLAI changes and disconnect"
        words = "Remove the listed MLAI changes from your code and stop future publishing."
    else:
        label = "Remove this article" if article else f"Remove {count}"
        words = "Your website stays connected. Your drafts stay in MLAI."
    if what.pages:
        words += " GitHub may need approval. Visitors may still see the pages until your host updates."
    if what.page:
        words += " The articles page stays if it contains your own content."
    elif page and not keep:
        words += " Your existing articles page stays."
    if disconnect:
        impact = decision["effects"]
        if impact["daily"]:
            words += " Daily topic discovery will stop."
        if impact["research"]:
            words += " Active research schedules will pause."
        if any(impact.values()):
            words += " Work already running can finish."
        words += " Disconnecting does not uninstall the GitHub app. Other tools may still use it."
        if any(job.kind == WebsiteJob.PUBLISH for job in website.jobs) or website.facts.get("older_proposals") or any(
                row.state == WebsiteChange.PUBLISHING for row in website.rows):
            words += " We’ll stop pending publishing work and may close unfinished MLAI requests on GitHub."
    return {**way, "scope": decision["scope"], "list": links, "retained": kept, "title": label + "?", "button": label, "words": words}


def checked(job, connection, *, rows=None, setup=None):
    """Check at claim and before every write, tolerating only changes this removal already took out."""
    from . import publishing, queue, ways_out

    plan = job.request.get(CAPABILITY)
    if not plan:
        return not authority.protected(connection)
    if not isinstance(plan, dict) or plan.get("scope") != presentation.method_digest({k: v for k, v in plan.items() if k != "scope"}):
        return False
    if setup is None:
        from .models import WebsiteSetup
        setup = WebsiteSetup.objects.filter(pk=connection.pk).only("facts").first()
    target = _target(connection, queue.address_of(connection, setup))
    if (any(plan.get(k) != v for k, v in target.items()) or plan.get("action") != ways_out.does(job)
            or publishing.connection_of(connection.organization) != connection):
        return False
    if job.kind == WebsiteJob.DISCONNECT and plan.get("effects") != effects(connection):
        return False
    if plan.get("article"):
        if (job.about != [queue.of_leaving(plan["article"])] or not publishing.may_publish(job.asked_by, connection.organization)):
            return False
    elif not authority.may_manage(connection.organization, job.asked_by):
        return False
    if rows is None:
        rows = list(WebsiteChange.objects.filter(connection=connection).defer("contents", "checked"))
    remaining = _rows(changes.what_is_on(rows))
    expected = plan["rows"]
    if any(expected.get(key) != value for key, value in remaining.items()):
        return False
    gone = set(expected) - set(remaining)
    own = {name for row in rows if row.kind == WebsiteChange.REMOVAL and row.state == WebsiteChange.LIVE
           and row.approved.get("at") == job.request["pressed"]["at"] and row.approved.get("by") == job.request["pressed"]["by"]
           for name in row.takes_out}
    return gone <= own <= set(plan["allowed"])


def save_effects(job, *, daily, research):
    """Record the actual transition in the existing job result, before setup details are cleared."""
    if job.request.get(CAPABILITY):
        job.result = {**job.result, "daily_stopped": daily, "research_paused": research}
        job.save(update_fields=["result"])


def receipt(job, answer):
    """Never infer a visitor check from a merge, a successful build or an inaccessible public page."""
    from . import ways_out, withdrawal_receipt

    review = job.request.get(RECEIPT) or {}
    result = job.result
    if job.state == WebsiteJob.CANCELLED:
        if result.get("scope_changed"):
            return {**answer, "title": "Review the affected pages again", "words": CHANGED}
        return answer
    return withdrawal_receipt.completed(answer, review, result, disconnect=job.kind == WebsiteJob.DISCONNECT,
                                        keep=ways_out.does(job) == ways_out.KEEP)
