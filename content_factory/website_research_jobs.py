"""A durable first read with a bounded wake-up pool and recovery by the existing minute sweep."""
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import BoundedSemaphore
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connections, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import Throttled

from . import startup_first_profile as first
from . import website_research as research
from .website_review import project

logger = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="website-read")
_capacity = BoundedSemaphore(4)
ACTION = "startup_autofill"


def wake_after_commit(org_id):
    """Only the durable intent is required. An unavailable executor cannot lose the job."""
    def enqueue():
        if not _capacity.acquire(blocking=False):
            return
        try:
            _pool.submit(_background, org_id)
        except RuntimeError:
            _capacity.release()
    transaction.on_commit(enqueue, robust=True)


def _background(org_id):
    try:
        close_old_connections()
        process(org_id)
    except Exception as exc:
        logger.warning("website_research_deferred org=%s error=%s", org_id, type(exc).__name__)
    finally:
        connections.close_all()
        _capacity.release()


def sweep(now=None):
    """Oldest due lease first, including unstarted jobs and records older than 24 hours."""
    from .models import OrganizationContentConfig
    if not research.enabled():
        return {"status": "disabled"}
    now = now or timezone.now()
    path = f"pillar_strategy__{first.FIRST_PROFILE_KEY}__{research.KEY}"
    due = OrganizationContentConfig.objects.filter(**{
        path + "__phase__in": research.ACTIVE, path + "__nextCheck__lte": now.isoformat(),
    }).order_by(path + "__nextCheck", "pk").values_list("organization_id", flat=True)[:first.SWEEP_LIMIT]
    for org_id in due:
        wake_after_commit(org_id)
    return {"status": "completed"}


def _actor(org, review):
    from founder_tools import membership
    from founder_tools.services import user_may_use_organization
    user = get_user_model().objects.filter(pk=review["actorId"], is_active=True).first()
    if (not user or org.domain != review["domain"]
            or not membership.companies_for_user(user).filter(pk=review["companyId"], organization=org).exists()
            or not user_may_use_organization(user, org)):
        return None
    if review.get("chatAccess"):
        from founder_tools.my_startup.api import require_my_startup_access
        from rest_framework.exceptions import APIException
        try:
            require_my_startup_access(user)
        except APIException:
            return None
    return user


def _key(review):
    return f"site-review:{review['lookupId']}:{review['attempt']}"


def _end(review, phase, reason=None):
    now = timezone.now().isoformat()
    if phase == "partial" and review.get("review") == "none":
        # An empty or timed-out read can still be reviewed using saved details.
        review.update(review="pending", reviewVersion=review["reviewVersion"] + 1)
    review.update(phase=phase, reason=reason, checkedAt=now, lease=None, leaseUntil=None,
                  nextCheck=(timezone.now() + timedelta(seconds=8)).isoformat())


@transaction.atomic
def _claim(org):
    config = first._locked_config(org)
    org.refresh_from_db()
    state = first.read_state(org, config)
    review = state.get(research.KEY)
    now = timezone.now()
    if not review or review["phase"] not in research.ACTIVE or not research.enabled():
        return None
    if review.get("leaseUntil") and parse_datetime(review["leaseUntil"]) > now:
        return None
    if not _actor(org, review):
        _end(review, "blocked", "permission_denied")
    else:
        until = (now + timedelta(seconds=75)).isoformat()
        review.update(lease=uuid4().hex, leaseUntil=until, nextCheck=until)
    first._write_state(config, state)
    return review if review["phase"] in research.ACTIVE else None


def _mutate(org, claimed, fn):
    """Lock again after every external boundary. Superseded attempts are history only."""
    with transaction.atomic():
        config = first._locked_config(org)
        org.refresh_from_db()
        state = first.read_state(org, config)
        review = state.get(research.KEY)
        if (not research.enabled() or not review or review["phase"] not in research.ACTIVE
                or any(review.get(k) != claimed.get(k) for k in
                       ("companyId", "siteRevision", "lookupId", "attempt", "actorId", "lease"))):
            return False
        if _actor(org, review) is None:
            _end(review, "blocked", "permission_denied")
            first._write_state(config, state)
            return False
        fn(review)
        first._write_state(config, state)
        return True


def _permit(user, org, claimed):
    from . import vibe_marketing_views as views
    from .billing import free_setup_actions, reserve_free_setup_use, get_content_factory_ai_agent_required_points
    if claimed.get("dispatch"):
        return claimed["dispatch"]
    required = get_content_factory_ai_agent_required_points(org.domain)
    balance = views._roo_points_balance_for_user(user) if required > 0 else None
    waiver = required > 0 and balance < required
    if waiver and ACTION not in free_setup_actions():
        _mutate(org, claimed, lambda r: _end(r, "blocked", "balance_required"))
        return None
    stamp = {}
    views._mark_roo_points_gate_authorized(stamp, domain=org.domain, action=ACTION,
                                           current_balance=None if waiver else balance)
    if type(stamp.get("roo_points_cost")) is not int or stamp["roo_points_cost"] != 0 or not stamp.get("roo_points_authorized"):
        _mutate(org, claimed, lambda r: _end(r, "blocked", "unavailable"))
        return None

    def reserve(review):
        if waiver and not review.get("reservation"):
            review["reservation"] = reserve_free_setup_use(user, ACTION, review["lookupId"])
        review["dispatch"] = stamp

    try:
        return stamp if _mutate(org, claimed, reserve) else None
    except Throttled as exc:
        def limited(review):
            _end(review, "blocked", "rate_limited")
            review["retryAt"] = (timezone.now() + timedelta(seconds=exc.wait or 60)).isoformat()
        _mutate(org, claimed, limited)
        return None


def _dispatch(org, user, claimed):
    from founder_tools.services import founder_actor_id_for_user, get_founder_company_context
    from . import vibe_marketing_views as views
    from .editorial_first_audience import market
    from .startup_research_draft import research_draft_payload
    from .service_capabilities import writable
    if not writable():
        _mutate(org, claimed, lambda r: _end(r, "blocked", "unavailable"))
        return None
    context = get_founder_company_context(user, company_id=claimed["companyId"])
    company = context.company
    if context.organization.pk != org.pk or context.organization.domain != claimed["domain"]:
        return None
    config = views._get_config(org)
    saved = research.approved_values(claimed, research.values(company, config))
    actor = founder_actor_id_for_user(user)
    # No separately fetched root-page metadata. The worker supplies the actual page and evidence.
    title = saved["name"] or first.derive_company_name(org.domain)
    payload = dict(domain=org.domain, company_id=str(company.pk), organization_id=str(org.pk),
                   company_name=title, brand_name=title,
                   location=company.location, country=market(company.location, org.domain),
                   company_linkedin_url=org.company_linkedin_url or "", slack_user_id=actor,
                   requested_by_slack_user_id=actor, request_source=views.CONTENT_FACTORY_REQUEST_SOURCE,
                   existing_fields={"brandName": title},
                   research_version=1, public_url=claimed["publicUrl"], site_revision=claimed["siteRevision"])
    payload = first.first_profile_payload(research_draft_payload(payload, saved), company=company)
    payload["client_request_id"] = _key(claimed)
    stamp = _permit(user, org, claimed)
    if not stamp:
        return None
    if claimed.get("sentAt"):
        remote = views._content_factory_remote_config()
        outcome, receipt = views._lookup_content_factory_dispatch_by_key(remote, _key(claimed))
        if outcome == "started" and receipt.get("run_id"):
            return views._create_local_run(
                workflow=ACTION, domain=org.domain, actor_id=actor, payload={**payload, **stamp},
                remote_data={"run_id": receipt["run_id"], "dispatch_recovered_by_key": True})
        if outcome == "rejected":
            def rejected(review):
                from .billing import release_free_setup_use
                if review.get("reservation") and not review.get("attempt"):
                    release_free_setup_use(user, ACTION, review["reservation"])
                    review["reservation"] = None
                _end(review, "blocked", "unavailable")
            _mutate(org, claimed, rejected)
            return None
        if outcome not in ("not_received", "received_not_started"):
            if parse_datetime(claimed["sentAt"]) <= timezone.now() - first.STALE_RUN_AFTER:
                _mutate(org, claimed, lambda r: _end(r, "partial", "timeout"))
            return None
    if not _mutate(org, claimed, lambda r: r.update(sentAt=r.get("sentAt") or timezone.now().isoformat())):
        return None
    return views._queue_content_factory_run(endpoint="website-research", workflow=ACTION,
                                            context=context, config=config, payload={**payload, **stamp})


def matches(org, review, run):
    data = first._mapping(run.run_request)
    return (str(run.organization_id) == str(org.pk) and run.workflow == ACTION and run.domain == review["domain"]
            and data.get("research_version") == 1 and data.get("client_request_id") == _key(review)
            and str(data.get("organization_id")) == str(org.pk) and str(data.get("company_id")) == review["companyId"]
            and data.get("site_revision") == review["siteRevision"] and data.get("public_url") == review["publicUrl"])


def finish(review, run):
    review["runId"] = str(run.run_id)
    if run.status not in first._TERMINAL:
        _end(review, "running")
        return
    if run.status == "cancelled":
        _end(review, "cancelled")
        return
    if run.status in ("denied", "blocked"):
        _end(review, "blocked", "unavailable")
        return
    if run.status != "completed" and first._transient_failure(run) and review["attempt"] == 0:
        _end(review, "queued")
        review.update(attempt=1, runId=None, sentAt=None, queuedAt=timezone.now().isoformat())
        return
    autofill = first.autofill_from_run(run)
    sources, suggestions = project(autofill.get("researchReview"), review["domain"], review["excludedCompetitors"],
                                   address=review["publicUrl"], market=first._mapping(run.run_request).get("country"))
    quality = first._mapping(autofill.get("researchQuality"))
    partial = (autofill.get("partial") is True or run.status != "completed" or quality.get("partial") is True
               or quality.get("status") in ("partial", "fallback"))
    reason = {"deadline": "timeout", "unreachable": "unreachable", "unsupported_redirect": "unsupported_redirect",
              "thin_page": "thin_page"}.get(str(quality.get("fallbackReason") or ""))
    if not suggestions:
        if run.status == "completed":
            _end(review, "partial", reason or "no_result")
        else:
            _end(review, "failed", "failed")
        return
    review.update(sources=sources, suggestions=suggestions, review="pending", reviewVersion=review["reviewVersion"] + 1)
    _end(review, "partial" if partial else "ready", (reason or "partial_result") if partial else None)


def process(org_id):
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun
    from . import vibe_marketing_views as views
    from .billing import release_free_setup_use
    org = Organization.objects.get(pk=org_id)
    claimed = _claim(org)
    if not claimed:
        return
    user = _actor(org, claimed)
    if not user:
        return
    key = _key(claimed)
    # Match by key even if the callback already rebound a provisional ID.
    run = ContentFactoryRun.objects.filter(organization=org, workflow=ACTION,
                                          run_request__client_request_id=key).first()
    if run is None:
        if claimed.get("runId"):
            return  # Never create another job because a recorded result is temporarily unavailable.
        run = _dispatch(org, user, claimed)
    elif matches(org, claimed, run) and run.status != "cancelled":
        if views._run_pending_remote_dispatch(run):
            run = views._resolve_dispatch_token_run(run) or run
        elif run.status in first._RUNNING:
            run = first._refresh_from_worker(run)
    if run is None or not matches(org, claimed, run):
        return

    def apply(review):
        # A lost acknowledgement creates a provisional BLOCKED row. Its token
        # must stay eligible for resolution, including on the first dispatch.
        pending = run.status != "cancelled" and views._run_pending_remote_dispatch(run)
        if ((pending or run.status in first._RUNNING) and review.get("sentAt")
                and parse_datetime(review["sentAt"]) <= timezone.now() - first.STALE_RUN_AFTER):
            _end(review, "partial", "timeout")
            return
        if pending:
            review["runId"] = str(run.run_id)
            _end(review, "running")
            return
        finish(review, run)
        # A local rejection with no remote id and no pending dispatch proves no work.
        if (review["attempt"] == 0 and run.run_id == key and review["phase"] in {"blocked", "failed"}
                and not views._run_pending_remote_dispatch(run) and review.get("reservation")):
            release_free_setup_use(user, ACTION, review["reservation"])
            review["reservation"] = None
    _mutate(org, claimed, apply)
