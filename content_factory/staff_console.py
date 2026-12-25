"""Staff startup projections and audited recovery actions; no founder authority bypass."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timezone as utc
import hashlib

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import F, Q, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from organizations.models import Organization
from founder_tools.models import VibeRaisingCompany
from workflow_runs.models import ContentFactoryRun
from community_chat.admin_access import AdminError, require_mlai_admin
from . import registry_policy
from .models import OrganizationContentConfig
from .staff_alert_rules import mapping, failure_code, open_alert, overdue, global_alerts
from .staff_escalation import ask_since, ladder as escalation_ladder
from .vibe_marketing_workflows import living_runs

ACTIONS = {"retry_now", "resolve_and_notify"}
RECEIPT_KEYS = ("self_heal_v1", "model_spend", "event_progress")


def require_staff(user):
    """Guard direct service calls as well as the verified-installation HTTP views."""
    require_mlai_admin(user)
    if not getattr(settings, "MY_STARTUP_STAFF_CONSOLE_ENABLED", False) or not getattr(user, "is_staff", False):
        raise AdminError()


def _orgs():
    return Organization.objects.select_related("content_config", "content_config__website_connection", "billing_user")


def _config(org):
    try:
        return org.content_config
    except OrganizationContentConfig.DoesNotExist:
        return None


def _alerts(org):
    return [v for v in mapping(mapping(getattr(_config(org), "pillar_strategy", None)).get("ops_alerts")).values() if isinstance(v, dict)]


def _companies(orgs):
    result = {}
    for company in VibeRaisingCompany.objects.filter(organization_id__in=[o.pk for o in orgs]).select_related("profile__user").order_by("created_at", "pk"):
        result.setdefault(company.organization_id, company)
    return result


def _latest_runs(orgs):
    return {run.organization_id: run for run in ContentFactoryRun.objects.filter(living_runs(), organization_id__in=[o.pk for o in orgs])
            .annotate(staff_rank=Window(RowNumber(), partition_by=[F("organization_id")],
                                      order_by=[F("created_at").desc(), F("pk").desc()])).filter(staff_rank=1)}


def _stuck(orgs, *, now):
    """Every current stop for these startups in one batch, so a stuck founder never reads as 'working'."""
    from .founder_stuck_alerts import stuck_conditions_by_organization
    return stuck_conditions_by_organization([o.pk for o in orgs], now=now)


def startup_row(org, company, run, *, now, stuck=()):
    """A pure projection over preloaded rows; never issue a query per startup.

    ``stuck`` holds the startup's preloaded stuck conditions
    (content_factory.founder_stuck_alerts). A founder with no ask and a stuck
    condition reads as ``stuck`` with the oldest reason, even when the newest
    run is still in progress or finished.
    """
    config = _config(org)
    result = mapping(getattr(run, "result", None))
    code = failure_code(run) if run else None
    heal = mapping(result.get("self_heal_v1"))
    # Read the P2 registry directly here: what staff see never depends on the founder projection's gates.
    # A code only the legacy registry knows falls back to it, the same lookup the stuck alert uses, so a stop
    # the founder can fix reads as Your turn in both places.
    registry = registry_policy.load_registry()
    entry = registry["by_code_v2"].get(code) if isinstance(code, str) else None
    asks = entry or (registry["by_code"].get(code) if isinstance(code, str) else None)
    ask = registry_policy.canonical_action_id(asks.get("action_id")) if asks and asks.get("failure_class") == "needs_user" else None
    status = getattr(run, "status", "")
    delivered = status in {"completed", "awaiting_approval", "approval_required"} or bool(result.get("draft_ready_v1"))
    state = "your_turn" if ask or status in {"awaiting_approval", "approval_required"} else "done" if delivered else "working"
    if state == "your_turn" and not ask:
        ask = "review_draft"
    stuck_reason = None
    if stuck and state != "your_turn":
        from .founder_stuck_alerts import describe
        state = "stuck"
        stuck_reason = describe(min(stuck, key=lambda condition: condition.stuck_since), now=now)
    workflow = getattr(run, "workflow", "")
    stage = ("website" if workflow == "startup_autofill" else "review" if delivered else "writing" if run else "first_article" if config and config.website_connection_id else "website")
    copy_id = "ask_"+ask if ask else None if delivered else registry_policy.founder_copy_id(code)
    if entry and status in {"failed", "blocked", "denied", "stopped"} and not ask and not (heal.get("mode") == "policy" and heal.get("next_at") and not heal.get("capped")):
        copy_id = "stopped"
    alerts = [r for r in _alerts(org) if open_alert(r)]
    owner = company.profile.user if company and company.profile_id else org.billing_user
    transitions = heal.get("history") if isinstance(heal.get("history"), list) else []
    return {"organizationId": org.pk, "companyId": str(company.pk) if company else None, "startupName": org.name,
            "domain": org.domain, "createdAt": org.created_at.isoformat(),
            "state": state, "stuckReason": stuck_reason, "stuckCount": len(stuck), "stage": stage, "ask": ask, "copyId": copy_id,
            "code": code, "runId": getattr(run, "run_id", None), "attempts": heal.get("attempts", 0), "capped": bool(heal.get("capped")),
            "lastTransitions": [{k: t.get(k) for k in ("at", "from", "to")} for t in transitions[-3:] if isinstance(t, dict)],
            "openAlerts": len(alerts), "oldestOpenAlertAt": min((r.get("queued_at", "") for r in alerts), default=None),
            "overdueAlerts": sum(overdue(r, now) for r in alerts), "ownerEmail": getattr(owner, "email", None),
            "supportCode": hashlib.sha256(str(getattr(run, "run_id", org.pk)).encode()).hexdigest()[:10],
            # F10: where this startup is on the escalation ladder (data only; the existing senders act on it).
            "escalation": escalation_ladder(now=now, stuck=() if state == "your_turn" else stuck, ask=ask if state == "your_turn" else None,
                                            ask_since=ask_since(config, ask) if state == "your_turn" else None)}


def startup_list(params, *, now=None):
    """50 results and a signed cursor using three queries, including overdue filtering."""
    now = now or timezone.now()
    since = params.get("since")
    query = _orgs().order_by("pk")
    if since:
        query = query.filter(created_at__gte=datetime.combine(date.fromisoformat(since), time.min, tzinfo=utc.utc))
    search = str(params.get("q") or "").strip()[:200]
    if search:
        query = query.filter(Q(name__icontains=search) | Q(domain__icontains=search) | Q(billing_user__email__icontains=search))
    orgs = list(query)
    overdue_count = sum(overdue(a, now) for org in orgs for a in _alerts(org))
    mode = params.get("alerts")
    if mode in {"open", "overdue"}:
        orgs = [o for o in orgs if any(overdue(a, now) if mode == "overdue" else open_alert(a) for a in _alerts(o))]
    offset = 0
    if params.get("cursor"):
        value = signing.loads(params["cursor"], salt="staff-startups", max_age=86400)
        offset = max(0, int(value["offset"]))
    # State filtering needs a run projection; keep its single batched query and then paginate.
    companies, runs, stuck = _companies(orgs), _latest_runs(orgs), _stuck(orgs, now=now)
    rows = [startup_row(org, companies.get(org.pk), runs.get(org.pk), now=now, stuck=stuck.get(org.pk, ()))
            for org in orgs]
    if params.get("state"):
        rows = [r for r in rows if r["state"] == params["state"]]
    page = rows[offset:offset+50]
    cursor = signing.dumps({"offset": offset+50}, salt="staff-startups") if len(rows) > offset+50 else None
    return {"results": page, "next": cursor, "overdueAlerts": overdue_count}


def startup_detail(organization_id, *, now=None):
    """Resolve personal identity and website support evidence only for authorized staff."""
    now = now or timezone.now()
    org = _orgs().get(pk=organization_id)
    company = _companies([org]).get(org.pk)
    runs = list(ContentFactoryRun.objects.filter(living_runs(), organization=org).order_by("-created_at", "-pk")[:10])
    stuck = _stuck([org], now=now).get(org.pk, ())
    row = startup_row(org, company, runs[0] if runs else None, now=now, stuck=stuck)
    from .founder_stuck_alerts import describe
    row["stuckReasons"] = [describe(condition, now=now) for condition in sorted(stuck, key=lambda c: c.stuck_since)]
    config = _config(org)
    website = config.website_connection if config else None
    row["runs"] = [{"runId": r.run_id, "status": r.status, "code": failure_code(r),
                    **{k: mapping(r.result).get(k) for k in RECEIPT_KEYS}} for r in runs]
    row["website"] = {"id": str(website.pk), "state": website.state, "repository": website.github_repo, "siteUrl": website.site_url} if website else None
    receipts = _alerts(org)
    row["alerts"] = [a for a in receipts if open_alert(a)] + sorted([a for a in receipts if not open_alert(a)], key=lambda a: a.get("acknowledged_at", ""), reverse=True)[:20]
    row["owner"] = {"userId": company.profile.user_id, "email": company.profile.user.email,
                    "name": company.profile.user.full_name} if company and company.profile_id else None
    return row


def alert_list(*, state="open", now=None):
    """Resolve organization labels at read time; global rule receipts have no startup."""
    now = now or timezone.now()
    result = []
    for org in _orgs().filter(content_config__isnull=False).order_by("pk"):
        for alert in _alerts(org):
            if overdue(alert, now) if state == "overdue" else open_alert(alert):
                result.append({**alert, "organizationId": org.pk, "startupName": org.name,
                               "ownerEmail": getattr(org.billing_user, "email", None)})
    result.extend(a for a in global_alerts(now=now) if (overdue(a, now) if state == "overdue" else open_alert(a)))
    return {"results": result, "overdueAlerts": sum(overdue(a, now) for a in result)}


def acknowledge_alert(alert_id, *, by_user):
    """Find the ids-only receipt and use the shared acknowledgement store."""
    from .founder_journey_alerts import acknowledge_founder_journey_alert
    from .staff_alert_rules import acknowledge_global
    require_staff(by_user)
    if alert_id.startswith("staff_alerts:global:"):
        return acknowledge_global(alert_id, by_user=by_user)
    row = OrganizationContentConfig.objects.select_related("organization").filter(pillar_strategy__ops_alerts__has_key=alert_id).first()
    return acknowledge_founder_journey_alert(row.organization, alert_id, by_user=by_user) if row else None


def _policy_retry_response(decision, receipt, *, now):
    """Only acknowledge a reservation accepted for this click, never a prior attempt."""
    result = mapping(receipt)
    pending = mapping(result.get("pending_action"))
    state = pending.get("state")
    action, attempt = decision.action, decision.attempt
    outcome = "unconfirmed"
    if state in ("uncertain", "reserved", "reconciliation_required"):
        # Dispatch may already have happened. Avoid prompting another attempt.
        outcome = "unconfirmed"
    elif (result.get("mode") == "observe" or result.get("status") in ("observe", "refused", "deferred")
          or state == "refused" or action in ("none", "stop", "observe", "await_owner")
          or result.get("last_action") in ("none", "stop", "observe", "await_owner")):
        outcome = "not_started"
    elif (state == "accepted" and result.get("mode") == "policy"
          and action and action == pending.get("action") == result.get("last_action")
          and type(attempt) is int and attempt > 0 and attempt == pending.get("attempt") == result.get("attempts")
          and result.get("last_action_at") == now.isoformat()):
        # apply() can return an old receipt if the decision changed under lock.
        outcome = "accepted"
    detail = {
        "accepted": "Retry accepted.",
        "not_started": "No retry started. Check the run for the next available action.",
        "unconfirmed": "The retry could not be confirmed. Check the run before trying again.",
    }[outcome]
    return {"status": "done" if outcome == "accepted" else "refused", "retryOutcome": outcome,
            "detail": detail, "receipt": receipt}


def _perform(action, run, org, user, *, now):
    if action == "retry_now":
        from .failure_policy_engine import apply, decide
        # Without the pause before the next try.
        decision = replace(decide(run, now=now), at=now)
        return _policy_retry_response(decision, apply(run, decision, now=now), now=now)
    else:
        from .founder_transitions import notify_team_resolved
        from .founder_journey_alerts import acknowledge_founder_journey_alert
        item = "article"
        for alert in _alerts(org):
            if alert.get("run_id") == run.run_id or mapping(alert.get("details")).get("item") == item:
                acknowledge_founder_journey_alert(org, alert["alert_id"], by_user=user)
        with transaction.atomic():
            config = OrganizationContentConfig.objects.select_for_update().get(organization=org)
            strategy = mapping(config.pillar_strategy)
            alerts = dict(mapping(strategy.get("ops_alerts")))
            for alert_id, alert in alerts.items():
                if isinstance(alert, dict) and (alert.get("run_id") == run.run_id or mapping(alert.get("details")).get("item") == item):
                    alerts[alert_id] = {**alert, "resolved_at": now.isoformat(), "resolved_by_user_id": user.pk}
            OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy={**strategy, "ops_alerts": alerts})
            count = notify_team_resolved(org, item, by_user=user)
        return {"status": "done", "detail": "Done.", "receipt": {"notified": count, "item": item}}


def perform_action(organization_id, data, *, by_user):
    """Claim a scoped idempotency key before executing an audited staff operation."""
    from founder_tools import idempotency as idem
    from uuid import uuid4
    require_staff(by_user)
    action = data.get("action")
    if action not in ACTIONS or not isinstance(data.get("runId"), str):
        raise ValueError("Choose an action and runId.")
    scope = ("staff_action", organization_id, by_user.pk)
    key = data.get("idempotencyKey")
    digest = idem.request_sha256(data)
    state, previous = idem.begin(scope, key, digest)
    if state == idem.REPLAY:
        return previous["status"], previous["body"], True
    if state != idem.NEW:
        return 409, {"status": "refused", "detail": idem.CONFLICT_DETAIL, "reason": idem.CONFLICT_REASON}, False
    try:
        org = _orgs().get(pk=organization_id)
        run = ContentFactoryRun.objects.get(living_runs(), organization=org, run_id=data["runId"])
        now = timezone.now()
        # Serialize different action keys for the same run with a cache claim; never hold DB locks across providers.
        from django.core.cache import cache
        lock = f"staff-action:run:{run.pk}"
        lock_token = uuid4().hex
        if not cache.add(lock, lock_token, 300):
            idem.abandon(scope, key, digest)
            return 409, {"status": "refused", "detail": idem.CONFLICT_DETAIL, "reason": idem.CONFLICT_REASON}, False
        try:
            response = _perform(action, run, org, by_user, now=now)
            with transaction.atomic():
                current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk, organization_id=org.pk)
                result = mapping(current.result)
                history = result.get("staff_actions_v1", [])
                history = history if isinstance(history, list) else []
                entry = {"action": action, "at": now.isoformat(), "by_user_id": by_user.pk,
                         "note": str(data.get("note") or "")[:500], "outcome": response["status"]}
                history = history[-19:] + [entry]
                ContentFactoryRun.objects.filter(pk=current.pk).update(result={**result, "staff_actions_v1": history})
            idem.finish(scope, key, digest, status=200, body=response)
        finally:
            if cache.get(lock) == lock_token:
                cache.delete(lock)
        return 200, response, False
    except Exception:
        idem.abandon(scope, key, digest)
        raise
