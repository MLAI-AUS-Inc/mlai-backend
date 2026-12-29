"""Durable, zero-cost public reads for Add. Never write suggestions to profile fields."""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from django.db import connections, transaction
from django.utils import timezone
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.response import Response

from founder_tools.models import VibeRaisingCompany
from founder_tools.website_address import parse, public_url, website_revision
from workflow_runs.models import ContentFactoryRun

from . import billing, startup_first_profile as first, startup_intake as intake
from .models import OrganizationContentConfig
from .saved_values import mapping, stamp

logger = logging.getLogger(__name__)
ACTION = "startup_autofill"
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="startup-read")
_SLOTS = BoundedSemaphore(4)
LEASE = timedelta(minutes=2)
RECOVERY_LIMIT = 3


def _background(company_id, lookup_id):
    try:
        dispatch(company_id, lookup_id)
    except Exception as exc:  # The committed marker will be revisited by the scheduler.
        logger.warning("startup_read_deferred error=%s", type(exc).__name__)
    finally:
        connections.close_all()
        _SLOTS.release()


def wake(company_id, lookup_id):
    """Best-effort wake after commit. Overflow and process loss use the same durable sweep."""
    if _SLOTS.acquire(blocking=False):
        try:
            _POOL.submit(_background, company_id, lookup_id)
        except RuntimeError:
            _SLOTS.release()


def _key(job):
    return f"first-profile:{job['id']}:{job['attempt']}"


def _current(company, state, config):
    org = company.organization
    return (not company.closed_at and state.get("intakeCompanyId") == str(company.pk)
            and state.get("websiteRevision") == website_revision(org, config=config)
            and state.get("publicUrl") == public_url(org, config=config))


def _change(org, lookup_id, attempt, mutate):
    """Write only into the same logical lookup and attempt that was observed."""
    def change(state):
        job = mapping(state.get("lookup"))
        if job.get("id") != lookup_id or job.get("attempt") != attempt:
            return None
        if job.get("state") not in ("pending", "running"):
            return None
        return state if mutate(job, state) else None
    return first._update_state(org, change)


def _get_run(org, job):
    rows = ContentFactoryRun.objects.filter(
        organization=org, workflow=ACTION, run_request__client_request_id=_key(job),
        run_request__intake_lookup_id=job["id"])
    if job.get("runId"):
        rows = rows.filter(run_id=job["runId"])
    return rows.first()


def legacy_start(company):
    """Old web clients can observe an enrolled lookup but cannot dispatch it again."""
    from . import vibe_marketing_views as views
    state = first.read_state(company.organization)
    if not state.get("intakeVersion"):
        return None
    job = mapping(state.get("lookup"))
    if job.get("id") and state.get("intakeCompanyId") == str(company.pk):
        run = _get_run(company.organization, job)
        if run is not None:
            return views._autofill_start_response(run, reused_active_run=True, research_company_id=company.pk)
    return Response({"code": "profile_lookup_managed", "reason": job.get("reason") or job.get("state"),
                     "companyId": str(company.pk), "detail": "Open your startup to check its details."}, status=409)


def _admit(user, domain, job):
    """Same balance rules as an explicit read. One reservation even across a lost response."""
    from . import vibe_marketing_views as views
    floor = views.get_content_factory_ai_agent_required_points(domain)
    balance = views._roo_points_balance_for_user(user) if floor > 0 else None
    if balance is None or balance >= floor:
        return balance, None
    if ACTION not in billing.free_setup_actions():
        raise PermissionError("balance")
    return None, billing.reserve_free_setup_use(user, ACTION, job["id"])


def _payload(company, job, address, revision, balance, actor_id):
    from . import vibe_marketing_views as views
    from .editorial_first_audience import market
    # No profile snapshot, email, ABN, invitations or draft work goes to a
    # public-site read. The dispatch key is immutable across transport retries.
    payload = first.first_profile_payload({
        "company_id": str(company.pk), "organization_id": str(company.organization_id),
        "company_name": company.name, "domain": address.host, "public_url": address.url,
        "website_revision": revision, "intake_lookup_id": job["id"],
        "persist": False, "country": market(company.location, address.host),
        "request_source": views.CONTENT_FACTORY_REQUEST_SOURCE,
        "slack_user_id": actor_id, "requested_by_slack_user_id": actor_id,
    }, company=company)
    payload["client_request_id"] = _key(job)
    if job["attempt"]:
        payload["first_profile_retry"] = True
    views._mark_roo_points_gate_authorized(payload, domain=address.host, action=ACTION, current_balance=balance)
    return payload


def dispatch(company_id, lookup_id, *, now=None):
    """Claim briefly under lock, reconcile by dispatch key, then call the worker outside the lock."""
    from django.contrib.auth import get_user_model
    from founder_tools.services import get_founder_company_context
    from . import vibe_marketing_views as views
    now = now or timezone.now()
    company = VibeRaisingCompany.objects.select_related("organization").filter(pk=company_id).first()
    if not company or not company.organization_id:
        return
    org = company.organization
    with transaction.atomic():
        config = first._locked_config(org)
        state = first.read_state(org, config)
        job = mapping(state.get("lookup"))
        if job.get("id") != lookup_id or job.get("state") != "pending" or not _current(company, state, config):
            return
        if (stamp(job.get("leaseUntil")) or now) > now:
            return
        job["leaseUntil"] = (now + LEASE).isoformat()
        job["deliveries"] = job.get("deliveries", 0) + 1
        first._write_state(config, state)

    def finish(status, reason, **values):
        def mark(current, _):
            if current["state"] != "pending" or current.get("deliveries") != job["deliveries"]:
                return False
            current.update(state=status, reason=reason, **values)
            return True
        _change(org, lookup_id, job["attempt"], mark)

    user = get_user_model().objects.filter(pk=job["userId"], is_active=True).first()
    if user is None or not intake._owner(user, company):
        return finish("blocked", "access_changed")
    run = _get_run(org, job)
    if run is None:
        if not intake.lookup_available(research=job.get("researchVersion") == 1):
            return finish("blocked", "disabled")
        if job["deliveries"] > RECOVERY_LIMIT or (stamp(job["requestedAt"]) + first.SWEEP_WINDOW <= now):
            return finish("failed", "dispatch_unconfirmed")
        address = parse(state["publicUrl"])
        try:
            context = get_founder_company_context(user, company_id=company.pk, persist_active=False)
            if context.organization.pk != org.pk:
                return finish("blocked", "access_changed")
            balance, handle = _admit(user, address.host, job)
        except Throttled as exc:
            retry_at = (now + timedelta(seconds=exc.wait or 86400)).isoformat()
            return finish("blocked", "rate_limited", retryAt=retry_at)
        except PermissionError:
            return finish("blocked", "insufficient_points")
        payload = _payload(company, job, address, state["websiteRevision"], balance, views.founder_actor_id_for_user(user))
        latest = first.read_state(org)
        if mapping(latest.get("lookup")).get("id") != lookup_id:
            if job["deliveries"] == 1 and not job["attempt"]:
                billing.release_free_setup_use(user, ACTION, handle)
            return
        run = views._queue_content_factory_run(endpoint="autofill", workflow=ACTION, context=context,
                                                config=config, payload=payload)
        if (not job["attempt"] and not views._run_pending_remote_dispatch(run)
                and run.status in views.FAILED_RUN_STATUSES and str(run.run_id) == _key(job)):
            billing.release_free_setup_use(user, ACTION, handle)
    if run.organization_id != org.pk or mapping(run.run_request).get("client_request_id") != _key(job):
        return finish("failed", "identity_changed")

    def record(current, saved):
        if current["state"] != "pending":
            return False
        current.update(state="running", reason=None)
        saved.update(runId=run.run_id, startedAt=now.isoformat())
        return True
    _change(org, lookup_id, job["attempt"], record)
    if run.status in first._TERMINAL and not views._run_pending_remote_dispatch(run):
        apply(company, run, now)


def _overview(text):
    """Offer the company overview, omitting the worker's internal writing brief."""
    if not isinstance(text, str):
        return ""
    # A structured brief may also contain prompts to fill in missing
    # evidence, competitor lists, suggested keywords and editorial guidance.
    # Those are not facts about the business the founder agreed to keep.
    parts = re.split(r"(?m)^#{1,6}[ \t]+([^\n]+)$", text[:8000])
    summary = parts[0]
    for title, body in zip(parts[1::2], parts[2::2]):
        if title.strip(" *:\r").casefold() in ("overview", "company overview", "positioning"):
            summary = body
            break
    summary = first._clean(summary, 4000)
    if summary.endswith("Review this profile before publishing."):
        return ""
    return summary


def proposals(result, public_address):
    """Project only bounded, reviewable fields. Inferred search terms never imply demand."""
    profile = first.site_profile_from_autofill(result) or {}
    values = first._candidates(result, {"siteProfile": profile})
    values.pop("fromHomepage")
    values["companyContext"] = _overview(result.get("companyContext"))
    values["seedKeywords"] = first._seed_list(result.get("seedKeywords"))
    competitors = []
    candidates = result.get("competitorDomains") or result.get("competitors")
    for item in candidates if isinstance(candidates, list) else []:
        text = first._clean((item.get("domain") or item.get("name")) if isinstance(item, dict) else item, 160)
        if text and text not in competitors:
            competitors.append(text)
    values["competitors"] = competitors[:16]
    values = {k: v for k, v in values.items() if v}
    homepage = mapping(profile.get("homepage"))
    origins = {key: "suggested" for key in values}
    for key, source in (("name", "title"), ("shortDescription", "description")):
        if values.get(key) and values[key] == homepage.get(source):
            origins[key] = "website"
    sources = []
    site = parse(public_address)
    prefix = urlsplit(site.url).path.rstrip("/")
    references = result.get("sources")
    for item in references if isinstance(references, list) else []:
        try:
            raw = str(mapping(item).get("url") or "")
            if not raw.startswith("https://"):
                continue
            address = parse(raw)
            path = urlsplit(address.url).path
            if address.host == site.host and prefix and not (path == prefix or path.startswith(prefix + "/")):
                continue
            if address.host != site.host and (prefix or item.get("type") == "website"):
                continue
            sources.append({"title": first._clean(item.get("title"), 100), "url": address.url})
        except (ValidationError, ValueError):
            continue
    return {"suggestions": values, "origins": origins, "sources": sources[:12]}


def apply(company, run, now):
    """Fence stale callbacks, including any delivered before a run ID was recorded."""
    from . import vibe_marketing_views as views
    org = company.organization
    request = mapping(run.run_request)
    if not org or run.organization_id != org.pk or request.get("company_id") != str(company.pk):
        return {"status": "superseded"}
    with transaction.atomic():
        config = first._locked_config(org)
        state = first.read_state(org, config)
        job = mapping(state.get("lookup"))
        if (not job.get("id") or job["id"] != request.get("intake_lookup_id") or not _current(company, state, config)
                or request.get("client_request_id") != _key(job) or request.get("public_url") != state.get("publicUrl")
                or request.get("website_revision") != state.get("websiteRevision")):
            return {"status": "superseded"}
        from founder_tools.services import organization_owner_user_id
        if organization_owner_user_id(org) != job.get("userId"):
            job.update(state="blocked", reason="access_changed")
            first._write_state(config, state)
            return {"status": "superseded"}
        if job["state"] != "running":
            return {"status": "pending" if job["state"] == "pending" else "already_applied"}
        started = stamp(state.get("startedAt")) or now
        stale = now - started >= first.STALE_RUN_AFTER
        unresolved = views._run_pending_remote_dispatch(run)
        if not stale and (run.status not in first._TERMINAL or unresolved):
            return {"status": "pending"}
        result = first.autofill_from_run(run)
        if (not result and not stale and first._transient_failure(run) and not job["attempt"]
                and not state.get("confirmedAt")):
            job.update(state="pending", attempt=1, deliveries=0, leaseUntil=None)
            state.pop("runId", None)
            first._write_state(config, state)
            transaction.on_commit(lambda: wake(company.pk, job["id"]), robust=True)
            return {"status": "retried"}
        review = proposals(result, state["publicUrl"])
        from .website_research import capture
        capture(review, result, state, request.get("country"))
        excluded = set(job.get("excludedAtStart", ()))
        if excluded and "competitors" in review["suggestions"]:
            kept = [value for value in review["suggestions"]["competitors"]
                    if value.lower().removeprefix("www.").rstrip(".") not in excluded]
            if kept:
                review["suggestions"]["competitors"] = kept
            else:
                review["suggestions"].pop("competitors")
                review["origins"].pop("competitors", None)
        quality = mapping(result.get("researchQuality"))
        if stale and (run.status not in first._TERMINAL or unresolved):
            job.update(state="failed", reason="timeout")
        elif not review["suggestions"]:
            job.update(state="failed", reason="empty_result" if run.status == "completed" else "provider_failed")
        else:
            partial = (run.status != "completed" or quality.get("status") in {"fallback", "partial"}
                       or quality.get("partial") or not review["suggestions"].get("shortDescription"))
            job.update(state="partial" if partial else "complete", review=review,
                       reason="limited_evidence" if partial else None)
        state.update(runId=run.run_id, appliedRunId=run.run_id, appliedAt=now.isoformat())
        first._write_state(config, state)
        return {"status": "applied"}


def sweep(now):
    """Recover missing run IDs and interrupted attempts, oldest checks first, bounded per tick."""
    from . import vibe_marketing_views as views
    rows = (OrganizationContentConfig.objects.filter(
        pillar_strategy__founder_first_profile__lookup__state__in=["pending", "running"])
        .select_related("organization").order_by("updated_at", "pk")[:first.SWEEP_LIMIT])
    for config in rows:
        state = first.read_state(config.organization, config)
        job = state["lookup"]
        try:
            if job["state"] == "pending":
                dispatch(state["intakeCompanyId"], job["id"], now=now)
                continue
            run = _get_run(config.organization, job)
            if run is None:
                def orphan(current, saved):
                    current.update(state="pending", leaseUntil=None)
                    return True
                _change(config.organization, job["id"], job["attempt"], orphan)
                continue
            if views._run_pending_remote_dispatch(run):
                run = views._resolve_dispatch_token_run(run) or run
            elif run.status in first._RUNNING:
                run = first._refresh_from_worker(run)
            first.apply_first_profile(run, now=now)
        except Exception as exc:
            logger.warning("startup_read_recovery_deferred error=%s", type(exc).__name__)
        finally:
            OrganizationContentConfig.objects.filter(pk=config.pk, updated_at=config.updated_at).update(updated_at=now)
