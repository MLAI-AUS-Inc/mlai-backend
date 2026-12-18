"""Single-use, free rechecks of changed Articles inputs. This path never dispatches generation."""
from __future__ import annotations

from datetime import timedelta
import logging
import re
import secrets
import time
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import article_recovery as recovery, website_goal as goals
from .article_recovery_agents import Changed
from .article_recovery_metrics import record
from .website_connections import contract_for
from .website_models import WebsiteConnectionOperation
from .website_operations import deletion_epoch
from .website_source_carry import compare_sources
from .website_source_sync import read_head

logger = logging.getLogger(__name__)
ACTION = "article-recheck"
POLICY = 1
MAX_PROOFS = 2
MAX_LOOKS = 8
LEASE = timedelta(minutes=6)
TTL = timedelta(minutes=30)
ACTIVE = ("ac_queued", "ac_checking", "ac_verifying")
HASH = re.compile("[0-9a-f]{64}")
mapping = recovery.mapping


def _jobs(case):
    site = case["site"]
    return site.operations.filter(generation=site.generation, action=ACTION, payload__case=case["id"]).order_by("-created_at", "-pk")


def _target(case):
    """Use only an owner-selected destination. Never guess /articles, a host alias or a mount."""
    from . import website_setup_consent as consent
    from .website_nested_review import scope_for
    site, op = case["site"], case["op"]
    goal = mapping(op.receipt.get("goal"))
    if (not consent.valid(goal) or goal["consent"]["owner_user_id"] != str(site.authorized_by_id)
            or goal.get("goal_id") != str(op.pk) or not site.organization.domain):
        return None
    values = goal["consent"]["answers"]
    # A private preview has both a sealed owner choice and a source-bound
    # dispatch record. Never advance the source of a missing or changed choice.
    preview = mapping(op.payload.get("article_preview"))
    deferred = values["billing"]["policy"] == "deferred"
    if deferred or "article_preview" in op.payload:
        if (not deferred or type(preview.get("version")) is not int or preview != {
                "version": 1, "mode": values["page_mode"], "route": values["page_route"],
                "source_sha": case["sourceSha"]}):
            return None
    origin = "https://" + site.organization.domain
    route = values["page_route"]
    if (site.site_url.rstrip("/") != origin or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.html?)?", route)):
        return None
    if site.app_root:
        nested = scope_for(site)
        if not nested or nested.get("origin") != origin or nested.get("route") != route:
            return None
    return {"action": "connect" if values["page_mode"] == "existing" else "add",
            "origin": origin, "listing": route if "." in route else route + "/"}


def _available(case):
    # A diagnosis alone does not establish a verifier. V1 replays only locked public builds.
    return (settings.ARTICLES_RECOVERY_CHECK_ENABLED and case["category"] == "public_build"
            and recovery.enabled(case["site"].organization_id) and _target(case) is not None)


def _state(job, case, now):
    if not job:
        return "idle"
    if job.state == "ac_queued" and job.created_at + LEASE <= now:
        return "review"
    if job.state in ACTIVE and (job.next_attempt_at is None or job.next_attempt_at <= now and job.state != "ac_queued"):
        return "unknown"
    if job.state == "ac_unknown":
        return "unknown"
    if job.payload["revision"] != case["revision"]:
        return "review" if job.state in ACTIVE else "idle"
    if job.state == "ac_verified" and (job.updated_at + TTL <= now or not _verified(job)):
        return "review"
    return {"ac_queued": "checking", "ac_checking": "checking", "ac_verifying": "verifying",
            "ac_verified": "verified", "ac_failed": "failed", "ac_unavailable": "unavailable",
            "ac_unchanged": "unchanged", "ac_unrelated": "unchanged", "ac_stale": "review"}.get(job.state, "unknown")


def status(case):
    now = timezone.now()
    rows = list(_jobs(case)[:MAX_LOOKS + 1])
    job = rows[0] if rows else None
    state = _state(job, case, now)
    used = sum("binding" in row.payload for row in rows)
    ready = _available(case)
    check = (ready and len(rows) < MAX_LOOKS and used < MAX_PROOFS
             and not any(row.state in (*ACTIVE, "ac_unknown", "ac_consumed") for row in rows)
             and state not in ("verified", "unknown"))
    if case["category"] != "platform" and not ready and state == "idle":
        state = "unavailable"
    resume = bool(ready and state == "verified" and _eligible(case, job, now))
    if state == "verified" and not resume:
        state = "review"
        check = False
    return {"state": state, "canCheck": bool(check), "canContinue": resume}


def _renewable(previous, case, sha):
    """A matching late webhook invalidates a proof. Permit one new check, never proof reuse."""
    if previous.state == "ac_verified" and previous.payload["revision"] == case["revision"]:
        return previous.updated_at + TTL <= timezone.now() and _verified(previous)
    saved = previous.payload
    goal = mapping(case["op"].receipt.get("goal"))
    site = case["site"]
    return bool(previous.state in ("ac_verified", "ac_stale")
        and saved["revision"] != case["revision"] and case["head"] == sha
        and saved.get("owner") == str(site.authorized_by_id) and saved.get("target") == _target(case)
        and saved.get("consent") == recovery.digest(goal.get("consent"))
        and recovery.source_chain(site, saved.get("scope"), goals.scope_for(site, case["companyId"]), sha))


def request_check(revalidate, key):
    """Reserve first. Refreshes, page loads and replies never start new work."""
    from .website_wakeups import submit_operation
    with transaction.atomic():
        case = revalidate(lock=True)
        site = case["site"]
        identifier = "articles:look:" + recovery.digest([case["id"], case["revision"], key])
        rows = _jobs(case)
        if rows.filter(idempotency_key=identifier).exists():
            return
        if not status(case)["canCheck"]:
            raise Changed()
        latest = rows.first()
        if latest and latest.updated_at > timezone.now() - timedelta(seconds=15):
            raise Changed()
        job = WebsiteConnectionOperation.objects.create(connection=site, generation=site.generation, action=ACTION,
            idempotency_key=identifier, state="ac_queued", next_attempt_at=timezone.now(),
            payload={"case": case["id"], "revision": case["revision"], "company": case["companyId"],
                     "policy": POLICY, "target": _target(case), "owner": str(site.authorized_by_id),
                     "scope": goals.scope_for(site, case["companyId"]),
                     "consent": recovery.digest(mapping(case["op"].receipt.get("goal")).get("consent")),
                     "prepare": str(case["op"].pk), "run": str(case["run"].pk)})
        record(case, "check", outcome="queued", nonce=job.pk)
        transaction.on_commit(lambda: submit_operation(advance, job.pk, recheck=True), robust=True)


def _resolve(job, *, lock=False):
    from founder_tools.models import VibeRaisingCompany
    site = job.connection
    company = VibeRaisingCompany.objects.filter(pk=job.payload["company"], organization_id=site.organization_id).first()
    if not company or not site.authorized_by or str(site.authorized_by_id) != job.payload["owner"]:
        return None
    case = recovery.selected(company, site.authorized_by, lock=lock)
    if (not case or case["site"].pk != job.connection_id or job.generation != case["site"].generation
            or case["id"] != job.payload["case"] or case["revision"] != job.payload["revision"]
            or not _available(case) or job.payload.get("policy") != POLICY or _target(case) != job.payload["target"]):
        return None
    return case


def _relevant(compare, case):
    """Reject ambiguous ancestry, truncated history and docs-only pushes. A diff is never proof."""
    if (not isinstance(compare, dict) or compare.get("status") != "ahead"
            or mapping(compare.get("merge_base_commit")).get("sha") != case["sourceSha"]):
        return False
    files = compare.get("files")
    if not isinstance(files, list) or not 0 < len(files) < 300:
        return False
    root = case["site"].app_root
    for item in files:
        path = mapping(item).get("filename")
        if (not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/")
                or root and not path.startswith(root + "/")):
            continue
        relative = path[len(root) + 1:] if root else path
        if relative.lower().startswith(("docs/", ".github/", "test/", "tests/")):
            continue
        if re.fullmatch(r"[\w./@+\[\]-]{1,512}\.(?:[cm]?[jt]sx?|html?|css|json|vue|astro|svelte|mdx|py|rb|php|go|rs|toml|ya?ml|lock|liquid|xml|tsx|twig|java|cs|sh|ejs|sql|graphql)", relative):
            return True
    return False


def _body(job, case, sha):
    return {**contract_for(case["site"]), **_target(case), "deletion_epoch": deletion_epoch(case["site"]),
            "version": POLICY, "operation_id": str(job.pk), "operation_attempt": 1, "setup_run_id": case["run"].run_id,
            "head_sha": sha, "source_sha": case["sourceSha"], "challenge": job.payload["challenge"]}


def _post(job, case, sha):
    from integrations import http_client
    from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config
    remote = _content_factory_remote_config()
    run_id = case["run"].run_id
    if not remote["enabled"] or not re.fullmatch("[A-Za-z0-9_-]{1,100}", run_id):
        return None
    url = f"{remote['base_url'].rstrip('/')}/api/runs/{run_id}/verify-original"
    body = _body(job, case, sha)
    headers = _content_factory_headers()
    # Publish exactly once. A later read can never create a job. Avoid a
    # synchronous 4-minute HTTP request through a shorter lived gateway.
    for poll in range(48):
        if poll:
            time.sleep(min(8, 2 + poll))
        if (job.next_attempt_at - timezone.now()).total_seconds() < 20:
            raise TimeoutError
        result = http_client.post(url + ("/status" if poll else ""), json=body, headers=headers,
                                  timeout=(4, 12), allow_redirects=False)
        if result.status_code == 202:
            continue
        if result.status_code == 409 and result.json() == {"check": "failed"}:
            return {}
        if result.status_code == 412 and result.json() == {"check": "unavailable"}:
            return None
        if result.status_code == 200:
            answer = result.json()
            if answer:
                return answer
        raise ValueError("Indeterminate verification")
    raise TimeoutError


def _verified(job, proof=None):
    proof = mapping(job.receipt if proof is None else proof)
    return (set(proof) == {"version", "binding", "source_sha", "copies", "devices", "inputs", "evidence", "check", "network"}
            and type(proof["version"]) is int and proof["version"] == POLICY and proof["network"] == "none"
            and type(proof["copies"]) is int and proof["copies"] == 2 and proof["devices"] == ["desktop", "mobile"]
            and proof["check"] == "verified" and proof["source_sha"] == job.payload.get("sha")
            and proof["binding"] == job.payload.get("binding")
            and all(HASH.fullmatch(str(proof[k])) for k in ("binding", "inputs", "evidence")))


def _release_read(job):
    """Release only this check's tokens after the final authority fence commits."""
    from .website_tokens import revoke_generation_tokens
    transaction.on_commit(lambda: revoke_generation_tokens(job.connection_id, f"operation:{job.pk}"), robust=True)


def _finish(job, state, receipt=None):
    changed = WebsiteConnectionOperation.objects.filter(pk=job.pk, action=ACTION, state=job.state, attempts=1,
        generation=job.generation, payload=job.payload).update(state=state, next_attempt_at=None,
            receipt=receipt or {}, updated_at=timezone.now())
    if changed and job.state == "ac_verifying":
        _release_read(job)
    if changed and getattr(job, "_case", None):
        record(job._case, "check", outcome=state.removeprefix("ac_"), nonce=job.pk)
    return state if changed else "lost"


def advance(identifier):
    """One lease, one network attempt. Never repeat an indeterminate verification."""
    now = timezone.now()
    query = WebsiteConnectionOperation.objects.filter(pk=identifier, action=ACTION)
    if not query.filter(state="ac_queued", attempts=0).update(state="ac_checking", attempts=1,
            next_attempt_at=now + LEASE, updated_at=now):
        return "skipped"
    job = query.first()
    if not job:
        return "lost"
    try:
        case = _resolve(job)
        if not case or now - job.created_at > LEASE:
            return _finish(job, "ac_stale")
        job._case = case
        sha = read_head(case["site"])
        if not sha:
            return _finish(job, "ac_unavailable")
        if sha == case["sourceSha"]:
            return _finish(job, "ac_unchanged")
        if not _relevant(compare_sources(case["site"], case["sourceSha"], sha), case):
            return _finish(job, "ac_unrelated")
        with transaction.atomic():
            case = _resolve(job, lock=True)
            if not case:
                return _finish(job, "ac_stale")
            rows = _jobs(case).exclude(pk=job.pk)
            if (rows.filter(state__in=(*ACTIVE, "ac_unknown", "ac_consumed")).exists()
                    or rows.filter(payload__has_key="binding").count() >= MAX_PROOFS):
                return _finish(job, "ac_stale")
            previous = rows.filter(payload__sha=sha, payload__policy=POLICY).first()
            if previous and not _renewable(previous, case, sha):
                return _finish(job, "ac_failed")
            job.payload = {**job.payload, "challenge": secrets.token_hex(32), "sha": sha,
                           "renewal": 1 if previous else 0}
            job.payload["binding"] = recovery.digest(_body(job, case, sha))
            updated = query.filter(state="ac_checking", next_attempt_at__gt=timezone.now()).update(
                payload=job.payload, state="ac_verifying", updated_at=timezone.now())
            if not updated:
                return "lost"
            job.state = "ac_verifying"
        proof = _post(job, case, sha)
        if proof is None:
            return _finish(job, "ac_unavailable" if _resolve(job) else "ac_stale")
        if proof == {}:
            return _finish(job, "ac_failed" if _resolve(job) else "ac_stale")
        if not _verified(job, proof):
            return _finish(job, "ac_unknown")
        if read_head(case["site"]) != sha:
            return _finish(job, "ac_stale")
        with transaction.atomic():
            if not _resolve(job, lock=True) or timezone.now() >= job.next_attempt_at:
                return _finish(job, "ac_stale")
            return _finish(job, "ac_verified", proof)
    except Exception:
        logger.warning("article_recheck_interrupted phase=%s", job.state)
        return _finish(job, "ac_unknown" if job.state == "ac_verifying" else "ac_unavailable")


def sweep():
    """Periodic fallback for lost on-commit wakeups. Never block refunds or staff deadlines."""
    from .website_wakeups import submit_operation
    now = timezone.now()
    jobs = WebsiteConnectionOperation.objects.filter(action=ACTION, next_attempt_at__lte=now)
    # A flag rollback cannot leave a queued check to run days later.
    queued = jobs.filter(state="ac_queued")
    if settings.ARTICLES_RECOVERY_ENABLED and settings.ARTICLES_RECOVERY_CHECK_ENABLED:
        queued = queued.filter(created_at__lte=now - LEASE)
    expired = queued.update(state="ac_stale", next_attempt_at=None, updated_at=now)
    for job in jobs.filter(state__in=("ac_checking", "ac_verifying")).order_by("next_attempt_at")[:20]:
        if jobs.filter(pk=job.pk, state=job.state).update(state="ac_unknown", next_attempt_at=None, updated_at=now):
            expired += 1
            if job.state == "ac_verifying":
                _release_read(job)
    scheduled = 0
    if settings.ARTICLES_RECOVERY_ENABLED and settings.ARTICLES_RECOVERY_CHECK_ENABLED:
        for identifier in jobs.filter(state="ac_queued").order_by("created_at").values_list("pk", flat=True)[:2]:
            scheduled += int(submit_operation(advance, identifier, recheck=True))
    return {"status": "completed", "submitted": scheduled, "expired": expired}


def permits_read(site, job, payload):
    """Validate the backend-reserved read lease. Callers cannot select or upgrade its permission."""
    if (job.state != "ac_verifying" or job.generation != site.generation or job.attempts != 1
            or job.next_attempt_at is None or job.next_attempt_at <= timezone.now()
            or any(payload.get(k) for k in ("run_id", "job_id", "setup_run_id"))
            or str(payload.get("operation_attempt")) != "1"
            or payload.get("expected_source_sha") != job.payload.get("sha")
            or str(payload.get("deletion_epoch")) != str(deletion_epoch(site))):
        return False
    case = _resolve(job)
    return bool(case and (payload.get("connection_target_id") or "") == (case["request"].get("connection_target_id") or "")
                and job.payload.get("binding") == recovery.digest(_body(job, case, job.payload["sha"])))


def holds_push(site, parent):
    """Respect a stopped assisted journey on both sides of a racing webhook."""
    if (not parent or parent.state not in ("needs_attention", "stopped") or not settings.ARTICLES_RECOVERY_CHECK_ENABLED
            or not recovery.enabled(site.organization_id)):
        return False
    case = recovery.resolve(site, company_id=mapping(parent.payload).get("company_id"), user_id=site.authorized_by_id)
    if not case or case["op"].pk != parent.pk or not _available(case):
        return False
    now = timezone.now()
    from django.db.models import Q
    if _jobs(case).filter(Q(state="ac_queued", created_at__gt=now - LEASE) |
                          Q(state__in=("ac_checking", "ac_verifying"), next_attempt_at__gt=now)).exists():
        return True
    if (not _resumable(case, timezone.now()) or case["head"] in ("", case["sourceSha"])):
        return False
    offer = status(case)
    # A worker may still be unwinding when its response is lost. Never let
    # the racing webhook turn an uncertain free check into new generation.
    if offer["state"] == "unknown":
        return _jobs(case).filter(state="ac_unknown", updated_at__gt=timezone.now() - LEASE).exists()
    return offer["canCheck"] or offer["canContinue"]


def _scope(case, job):
    """Accept only trusted source edges, or a fresh read of a never verified site at handback."""
    from . import website_reconciliation, website_wakeups
    op, site = case["op"], case["site"]
    goal = mapping(op.receipt.get("goal"))
    sha = job.payload["sha"]
    old = goal.get("scope")
    new = goals.scope_for(site, case["companyId"])
    if not goals.valid_goal(goal, old):
        return None
    if goals.scope_matches(old, new):
        if (case["head"] not in ("", case["sourceSha"]) or not website_wakeups.enabled()
                or not website_reconciliation._never_verified(site)):
            return None
        # The proof covers one exact public commit. No prior publish proof may be carried.
        return {**new, "configuration_revision": new["configuration_revision"] + 1}
    if case["head"] == sha and recovery.source_chain(site, old, new, sha):
        return new
    return None


def _resumable(case, now):
    """A recheck never renews payment, approval, exhausted budgets or staff/worker-owned work."""
    from . import website_goal_budget as budgets, website_setup_consent as consent, website_readiness_rules, website_setup_preview
    from .website_run_authority import event_owned
    site, op = case["site"], case["op"]
    goal = mapping(op.receipt.get("goal"))
    if (not settings.ARTICLES_RECOVERY_CONTINUE_ENABLED or not _available(case) or case["optional"]
            or goal.get("target") != "ready" or not goals.enrolled(site.organization_id)
            or not website_setup_preview.required(case["run"])
            or event_owned(case["run"]) or website_readiness_rules.holds_prepare(site)
            or any(op.receipt.get(k) for k in ("first_article_billing", "first_article_billing_wait",
                "first_article_billing_wait_error", "first_article_run_id", "budget_stop_reason",
                "strategy_observation_invalid", "remote_cleanup_pending", "remote_outcome_unknown"))
            or any(not budgets.numeric(mapping(goal.get("budget_used")).get(k)) for k in ("active_seconds", "model_cost"))
            or goal.get("cost_pending_run_ids") or budgets.exhaustion(goal, now=now, action="setup")
            or not consent.valid(goal) or goal["consent"]["answers"]["publish_mode"] != "review"
            or site.operations.filter(action="source-reverify", generation=site.generation,
                state__in=("pending", "running")).exists()):
        return False
    return True


def _eligible(case, job, now, *, lock=False):
    from copy import copy
    from . import website_setup_consent as consent, website_setup_restart
    from .models import OrganizationContentConfig
    from .website_goal_runner import retain_child_references
    site, op = case["site"], case["op"]
    goal = mapping(op.receipt.get("goal"))
    if (job.state != "ac_verified" or job.updated_at + TTL <= now or not _verified(job)
            or job.payload["revision"] != case["revision"] or job.payload["case"] != case["id"]
            or not _resumable(case, now)
            or job.payload["binding"] != recovery.digest(_body(job, case, job.payload["sha"]))):
        return None
    scope = _scope(case, job)
    if not scope:
        return None
    config = OrganizationContentConfig.objects.get(website_connection=site, organization_id=site.organization_id)
    # Run the existing restart guards against a copy with only the proven source edge advanced.
    # The saved parent is historical, including all its receipt and ledger fields.
    staged = copy(op)
    staged.connection = copy(site)
    staged.connection.configuration_version = scope["configuration_revision"]
    rebound = {**goal, "scope": scope, "consent": consent.rebind_trusted_source(goal, scope)}
    staged.receipt = {**op.receipt, "goal": rebound}
    offer = website_setup_restart._recovery(staged, config, lock=lock)
    restart = mapping(offer.get("restart_setup"))
    if restart.get("setup_run_id") != case["run"].run_id:
        return None
    try:
        rebound = retain_child_references(rebound, op.receipt)
        rebound = goals.refresh_goal(rebound, {}, scope=scope, source_sha=job.payload["sha"], now=now)
    except ValueError:
        return None
    return config, rebound, restart


def _record_missing_push(case, sha):
    """Only after explicit continue, mirror a missing webhook on this one never-verified connection."""
    from .website_contract import evidence_digest
    from .website_models import WebsiteScanSnapshot
    from .website_goal_scope import record_source_transition
    site = case["site"]
    _, created = WebsiteScanSnapshot.objects.get_or_create(connection=site, generation=site.generation,
        run_id=f"github-head:{sha}", fingerprint=evidence_digest({"source_sha": sha}),
        defaults={"source_sha": sha, "detector_version": "github_head",
                  "evidence": {"source": "github_head_verification", "branch": site.branch}})
    if not created:
        raise Changed()
    previous = site.configuration_version
    site.configuration_version += 1
    record_source_transition(site, previous_revision=previous, source_sha=sha)
    site.save(update_fields=["configuration_version", "updated_at"])


def consume(company, user, revalidate, data):
    """Single-use explicit handback. Dispatch stays in the ordinary fenced preparation worker."""
    from . import website_goal as goals, website_setup_consent as consent, website_setup_restart
    from .website_goal_audit import seed
    from .service_capabilities import require_writable
    require_writable()
    token = recovery.digest([str(company.pk), str(user.pk), data])
    if WebsiteConnectionOperation.objects.filter(action=ACTION, state="ac_consumed",
            connection__organization_id=company.organization_id, connection__authorized_by_id=user.pk,
            payload__consumption=token).exists():
        return
    initial = revalidate()
    candidate = _jobs(initial).first()
    if not candidate or not _eligible(initial, candidate, timezone.now()):
        raise Changed()
    sha = candidate.payload["sha"]
    if read_head(initial["site"]) != sha:
        raise Changed()
    with transaction.atomic():
        case = revalidate(lock=True)
        parent, site, now = case["op"], case["site"], timezone.now()
        job = _jobs(case).select_for_update().first()
        if not job or job.pk != candidate.pk:
            raise Changed()
        allowed = _eligible(case, job, now, lock=True)
        if not allowed:
            raise Changed()
        config, goal, restart = allowed
        if goal["scope"]["configuration_revision"] != site.configuration_version:
            _record_missing_push(case, sha)
        if _scope({**case, "head": sha}, job) != goal["scope"]:
            raise Changed()
        identifier = uuid4()
        goal.update(goal_id=str(identifier), predecessor_goal_id=str(parent.pk), current_source_sha=sha)
        goal.pop("completed_source_sha", None)
        original = goal["consent"]
        goal["consent"] = consent.seal(goal, original["answers"], user_id=user.pk, now=goals.stamp(original["accepted_at"]))
        if not consent.valid(goal):
            raise Changed()
        payload = {**parent.payload, "recovery_check": str(job.pk)}
        if "article_preview" in payload:
            # Only this explicit, single-use handback verified sha and the
            # original choice under lock. The setup worker must still find
            # that exact destination in a fresh inventory at the new source.
            payload["article_preview"] = {**payload["article_preview"], "source_sha": sha}
        successor = WebsiteConnectionOperation.objects.create(pk=identifier, connection=site, generation=site.generation,
            action="prepare", state="pending", idempotency_key="articles:continue:" + str(job.pk),
            attempts=parent.attempts, payload=payload,
            receipt={**parent.receipt, "goal": goal})
        seed(successor, from_start=False, now=now)
        website_setup_restart._restart(successor, config, restart)
        # Preserve cumulative limits even across an ordinary restart's per-step resets.
        for field in ("deployment_attempts", "step_failures"):
            if field in parent.receipt:
                successor.receipt[field] = parent.receipt[field]
        successor.save(update_fields=["receipt", "updated_at"])
        job.state = "ac_consumed"
        job.payload = {**job.payload, "consumption": token, "successor": str(identifier)}
        job.save(update_fields=["state", "payload", "updated_at"])
        record(case, "continuation", outcome="reserved", nonce=job.pk)
