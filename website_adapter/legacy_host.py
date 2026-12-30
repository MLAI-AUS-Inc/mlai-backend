"""Finish looking for an already merged, legacy Articles page. Never resume delivery."""
from datetime import timedelta
from urllib.parse import urljoin

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import authority, changes
from .directory_contract import CAPABILITY, PRIVATE, digest, public
from .models import WebsiteChange, WebsiteJob, WebsiteSetup

# Backend only. The old request and sender checkpoint are never sent to the observer.
MARK = "_legacy_host_visit"
HOST = ("press_publish_at_host", "publish_it_yourself")


def waiting(job):
    """A founder still needs the original host instructions, even if proof is incomplete."""
    return (job.kind == WebsiteJob.PUBLISH and job.state in (WebsiteJob.NEEDS_FOUNDER, WebsiteJob.WORKING)
            and job.problem in HOST and isinstance(job.request, dict) and CAPABILITY not in job.request
            and isinstance(job.result, dict) and job.result.get("merged") is True
            and bool(job.result.get("published_as")) and job.request.get("articles") == []
            and bool(job.request.get("setup")))


def target(job, connection, setup, rows):
    """Bind observation to the exact merged setup still on this connected website."""
    from . import publishing, queue

    if (not waiting(job) or job.stop or not setup or not isinstance(setup.facts, dict) or PRIVATE in setup.facts
            or connection.state != connection.State.CONNECTED or job.connection_id != connection.pk
            or setup.connection_id != connection.pk or publishing.connection_of(connection.organization) != connection
            or job.request.get("there_again") or job.request.get("reconcileOnly") or job.result.get("opened")
            or any(r.state == WebsiteChange.PUBLISHING or not isinstance(r.landed, dict) for r in rows)):
        return ""
    key = job.request["setup"]
    row = next((r for r in reversed(changes.what_is_on(rows)) if r.kind == WebsiteChange.SETUP), None)
    if (not row or row.connection_id != connection.pk or str(row.pk) != key or job.about != [queue.of_setup(key)]
            or not isinstance(row.made, dict) or row.landed.get("seen_live_at") or row.landed.get("directory_verified")):
        return ""
    sent = job.saved
    for part in ("sender", "there", "sent"):
        if not isinstance(sent, dict) or not isinstance(sent.get(part), dict):
            return ""
        sent = sent[part]
    if not isinstance(sent.get("landed"), dict) or set(sent["landed"]) != {key}:
        return ""
    landed = sent["landed"][key]
    author = job.result["published_as"]
    if (not isinstance(author, str) or not author.strip() or not isinstance(landed, dict)
            or not isinstance(sent.get("merged"), str) or not sent["merged"]
            or not connection.branch or sent.get("branch") != connection.branch
            or not row.landed.get("commit") or row.landed["commit"] != landed.get("commit")
            or author != row.landed.get("published_as") or author != landed.get("published_as")):
        return ""
    site = public(setup.facts.get("address") or connection.site_url)
    paths = row.made.get("addresses")
    if (not site.startswith("https://") or not isinstance(paths, list) or len(paths) != 1
            or not isinstance(paths[0], str) or not paths[0].startswith("/") or paths[0].startswith("//")):
        return ""
    path = paths[0]
    words = row.made.get("words") or {}
    url = public(urljoin(site.rstrip("/") + "/", path.lstrip("/")))
    if (not url or job.result.get("links") != {key: url} or not isinstance(words, dict)
            or set(words) != {path} or not isinstance(words[path], list)
            or not words[path] or not all(isinstance(text, str) and text.strip() for text in words[path])):
        return ""
    return digest([str(job.pk), authority.revision(connection), site, key, row.landed, row.made, author, url])


def current(job):
    """Recheck against the current ledger at each token and completion boundary."""
    setup = WebsiteSetup.objects.filter(pk=job.connection_id).only("facts").first()
    rows = WebsiteChange.objects.filter(connection=job.connection_id).defer("contents", "checked")
    proof = target(job, job.connection, setup, list(rows))
    return bool(proof and proof == job.request.get(MARK))


def claim(job, worker, connection, setup, rows):
    """Reuse the visitor-only worker protocol. Never expose the old delivery checkpoint."""
    from . import queue

    proof = target(job, connection, setup, rows)
    if not proof or job.request.get(MARK, proof) != proof:
        return None
    job.request = {**job.request, MARK: proof}
    job.state, job.worker, job.lease_until = WebsiteJob.WORKING, worker, timezone.now() + queue.LEASE
    job.save(update_fields=["request", "state", "worker", "lease_until", "updated_at"])
    key = job.request["setup"]
    return {"id": str(job.pk), "kind": job.kind, "attempts": 1, "problem": job.problem,
            "request": {"there_again": True, "setup": key, "articles": []}, "saved": {},
            "website": queue.about(connection, setup), "setup": queue._setup(setup), "author": {},
            "changes": [changes.sent(r, contents=False) for r in rows if str(r.pk) == key], "others": []}


def observed(job, updates):
    """Only the exact original URL can receive a historical visitor timestamp."""
    if len(updates) != 1 or not isinstance(updates[0], dict):
        return False
    key = job.request["setup"]
    update = updates[0]
    landing = update.get("landed")
    if (set(update) != {"id", "landed"} or update["id"] != key or not isinstance(landing, dict)
            or set(landing) - {"address", "seen_live_at", "by_hand"}
            or not landing.get("address") or job.result.get("links") != {key: landing["address"]}):
        return False
    if not isinstance(landing.get("seen_live_at"), str):
        return False
    try:
        seen = parse_datetime(landing["seen_live_at"])
    except ValueError:
        return False
    return bool(seen and timezone.is_aware(seen))


def heartbeat(job, setup, updates):
    """Ignore worker checkpoints. End this visit if it moved to a different address or changed the ledger."""
    from . import queue

    if job.stop or updates and not observed(job, updates):
        return False
    if setup:
        facts = setup.get("facts")
        if set(setup) != {"facts"} or not isinstance(facts, dict):
            return False
        record = WebsiteSetup.objects.filter(pk=job.connection_id).only("facts").first()
        if not record or facts.get("address", queue.address_of(job.connection, record)) != queue.address_of(job.connection, record):
            return False
    return True


def finish(job, answer):
    """Leave failures and quiet workers retryable, preserving the founder's action and original proof."""
    now = timezone.now()
    result = answer.get("result") or {}
    if job.stop == "cancel":
        job.state, job.ended_at = WebsiteJob.CANCELLED, now
    elif (answer.get("state") == WebsiteJob.DONE and result.get("opened") is True and not answer.get("setup")
          and not answer.get("problem") and not result.get("left_out")
          and result.get("links") == job.result.get("links") and observed(job, answer.get("changes") or [])
          and current(job)):
        key = job.request["setup"]
        row = WebsiteChange.objects.select_for_update().get(connection=job.connection_id, pk=key)
        row.landed = {**row.landed, "address": job.result["links"][key], "seen_live_at": now.isoformat()}
        row.save(update_fields=["landed", "updated_at"])
        job.state, job.ended_at = WebsiteJob.DONE, now
        job.result = {**job.result, "opened": True}
        job.problem, job.problem_words, job.link = "", "", ""
    else:
        job.state = WebsiteJob.NEEDS_FOUNDER
    job.not_before = now + timedelta(hours=1) if job.state == WebsiteJob.NEEDS_FOUNDER else None
    job.lease_until, job.stop = None, ""
    job.save(update_fields=["state", "ended_at", "not_before", "lease_until", "stop", "result",
                            "problem", "problem_words", "link", "updated_at"])
