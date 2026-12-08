"""The 9 am staff summary of founders with an open problem (plan F7).

One Slack post per Melbourne day, at or after ``SUMMARY_HOUR``, in the ops
channel the founder-journey alerts use. It lists every open problem: a startup
and product whose first alert was posted in the last ``INCIDENT_WINDOW`` and
has not cleared. For each it says how long it has been open, who acts next,
and how many updates its thread got in the last day, so a week of alerts can
be read in two minutes.

Runs at the end of every founder-journey alert sweep tick; the per-day cache
key makes it post once.
It is on whenever founder-journey alerts are on
(``ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED``) and problem threads are on
(``ARTICLES_FOUNDER_ALERT_THREADS_ENABLED``), and can be turned off alone with
``ARTICLES_FOUNDER_ALERT_SUMMARY_ENABLED`` (off under tests, so sweep tests
count only alerts).
"""
from __future__ import annotations

from datetime import timedelta
import logging
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)
LOCAL = ZoneInfo("Australia/Melbourne")
SUMMARY_HOUR = 9
SUMMARY_LAST_HOUR = 12
MAX_LINES = 25
CACHE_TTL = 60 * 60 * 36
# Who acts next, by alert reason. Everything else is ours.
FOUNDER_REASONS = frozenset({"your_turn_72h", "ask_waiting", "domain_claim_disputed", "join_request_unanswered"})
PRODUCT_LABELS = {"monthly_update": "Monthly update", "website": "Website", "articles": "Articles",
                  "startup": "Startup"}


def open_problems(index, *, now, workflows=None) -> list[dict]:
    """Each open problem from the receipt index, oldest first.

    ``index`` is ``[(organization_id, {alert_id: receipt})]``. A problem is a
    sent top-level receipt (no ``thread_ts``) younger than the incident window
    that has not been resolved; its thread is every receipt sent with
    ``thread_ts`` equal to its message id. ``workflows`` maps a receipt's
    ``run_pk`` to its run's workflow, for receipts that carry no product.
    """
    workflows = workflows or {}
    from .founder_journey_alerts import INCIDENT_WINDOW, _timestamp, incident_product
    problems = []
    for organization_id, receipts in index:
        sent = [receipt for receipt in receipts.values()
                if isinstance(receipt, dict) and receipt.get("state") == "sent" and receipt.get("message_id")]
        replies = {}
        for receipt in sent:
            if receipt.get("thread_ts"):
                replies.setdefault(str(receipt["thread_ts"]), []).append(receipt)
        for receipt in sent:
            started = _timestamp(receipt.get("sent_at"))
            if (receipt.get("thread_ts") or receipt.get("resolved_at") or started is None
                    or now - started > INCIDENT_WINDOW):
                continue
            thread = replies.get(str(receipt["message_id"]), [])
            latest = [reply for reply in thread
                      if (at := _timestamp(reply.get("sent_at"))) is not None and now - at <= timedelta(days=1)]
            reasons = [receipt.get("alert_reason"), *(reply.get("alert_reason") for reply in thread)]
            problems.append({
                "organization_id": organization_id,
                # Alerts sent before problem threads carry no product: derive it.
                "product": receipt.get("product") or incident_product(receipt, workflows.get(receipt.get("run_pk"), "")),
                "reason": receipt.get("alert_reason") or "",
                "started": started,
                "updates_today": len(latest),
                "new": now - started <= timedelta(days=1),
                "owner": "founder" if reasons[-1] in FOUNDER_REASONS else "MLAI",
                "acknowledged": bool(receipt.get("acknowledged_at")),
            })
    return sorted(problems, key=lambda item: item["started"])


def receipt_workflows(index) -> dict:
    """``run_pk`` -> workflow for receipts sent without a product (one query)."""
    from workflow_runs.models import ContentFactoryRun
    run_pks = {receipt.get("run_pk") for _organization_id, receipts in index for receipt in receipts.values()
               if isinstance(receipt, dict) and not receipt.get("product") and isinstance(receipt.get("run_pk"), int)}
    if not run_pks:
        return {}
    return dict(ContentFactoryRun.objects.filter(pk__in=run_pks).values_list("pk", "workflow"))


def founder_step(organization_id):
    """The founder's own next step for this startup ("Connect your website"), or None.

    A startup without a draft is only waiting on MLAI when the founder has nothing
    left to do; the journey's ``action`` is the founder's turn.
    """
    from founder_tools.models import VibeRaisingCompany
    from organizations.models import Organization
    from .founder_journey import project_founder_journey
    company = (VibeRaisingCompany.objects.filter(organization_id=organization_id, profile__user__isnull=False)
               .select_related("profile__user").order_by("created_at").first())
    organization = Organization.objects.filter(pk=organization_id).first()
    if company is None or organization is None:
        return None
    from django.db import transaction
    try:
        with transaction.atomic():  # a savepoint: a failed read never breaks the caller's transaction
            journey = project_founder_journey(organization, user=company.profile.user, company=company)
    except Exception:  # noqa: BLE001 - a summary line never fails the post
        logger.warning("founder_alert_summary_step_failed org_id=%s", organization_id, exc_info=True)
        return None
    action = (journey or {}).get("action") if isinstance(journey, dict) else None
    label = action.get("label") if isinstance(action, dict) else None
    return str(label or "").strip() or None


def with_founder_steps(problems, step=founder_step) -> list[dict]:
    """Mark "no draft" problems whose founder still has a step as the founder's turn."""
    steps = {}
    for problem in problems:
        if problem["reason"] != "no_draft_24h":
            continue
        organization_id = problem["organization_id"]
        if organization_id not in steps:
            steps[organization_id] = step(organization_id)
        if steps[organization_id]:
            problem.update(owner="founder", founder_step=steps[organization_id])
    return problems


def group_problems(problems) -> list[dict]:
    """One problem per startup and product: the oldest start, the latest reason and owner, and an alert count."""
    groups = {}
    for problem in sorted(problems, key=lambda item: item["started"]):
        key = (problem["organization_id"], problem["product"])
        group = groups.get(key)
        if group is None:
            groups[key] = {**problem, "alerts": 1}
            continue
        group.update(reason=problem["reason"], owner=problem["owner"], alerts=group["alerts"] + 1,
                     founder_step=problem.get("founder_step"),
                     updates_today=group["updates_today"] + problem["updates_today"],
                     new=group["new"] and problem["new"],
                     acknowledged=group["acknowledged"] and problem["acknowledged"])
    # Ours first, then the founder's; oldest first within each.
    return sorted(groups.values(), key=lambda item: (item["owner"] != "MLAI", item["started"]))


def summary_text(problems, domains, *, now) -> str:
    """The Slack message: a headline, then one line per startup and product."""
    problems = group_problems(problems)
    if not problems:
        return "Founder problems, 9 am: nothing open. No founder has been stuck in the last 7 days."
    new = sum(problem["new"] for problem in problems)
    ours = sum(problem["owner"] == "MLAI" for problem in problems)
    startups = len({problem["organization_id"] for problem in problems})
    lines = [f"Founder problems, 9 am: {len(problems)} open across {startups} startups, "
             f"{new} new since yesterday, {ours} waiting on MLAI."]
    for problem in problems[:MAX_LINES]:
        hours = int((now - problem["started"]).total_seconds() // 3600)
        age = f"{hours} h" if hours < 48 else f"{hours // 24} days"
        domain = domains.get(problem["organization_id"]) or f"org {problem['organization_id']}"
        alerts = problem.get("alerts", 1)
        parts = [f"• {domain}: {PRODUCT_LABELS.get(problem['product'], problem['product'])}, open {age},",
                 f"waiting on {problem['owner']}"
                 + (f" to {problem['founder_step'][:1].lower()}{problem['founder_step'][1:]}" if problem.get("founder_step") else "")
                 + f" ({problem['reason']}"
                 + (f", {alerts} alerts)." if alerts > 1 else ").")]
        if problem["updates_today"]:
            parts.append(f"{problem['updates_today']} update{'s' if problem['updates_today'] != 1 else ''} today.")
        if problem["acknowledged"]:
            parts.append("Acknowledged.")
        lines.append(" ".join(parts))
    if len(problems) > MAX_LINES:
        lines.append(f"…and {len(problems) - MAX_LINES} more in the staff console.")
    return "\n".join(lines)


def post_daily_summary(now=None) -> dict:
    """Post today's summary once, at or after 9 am Melbourne time."""
    from .founder_journey_alerts import SLACK_CHANNEL_PATTERN, _post, _receipt_index, problem_threads_enabled
    if (not getattr(settings, "ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED", False)
            or not getattr(settings, "ARTICLES_FOUNDER_ALERT_SUMMARY_ENABLED", True)
            or not problem_threads_enabled()):
        return {"status": "disabled"}
    now = now or timezone.now()
    local = timezone.localtime(now, LOCAL)
    if local.hour < SUMMARY_HOUR:
        return {"status": "waiting"}
    if local.hour >= SUMMARY_LAST_HOUR:
        # A deploy or outage after noon skips the day rather than post a "9 am" summary at night.
        return {"status": "missed"}
    channel = str(getattr(settings, "CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID", "") or "").strip()
    if not SLACK_CHANNEL_PATTERN.fullmatch(channel):
        return {"status": "unconfigured"}
    key = f"founder-alert-summary:{local.date().isoformat()}"
    if not cache.add(key, "posting", CACHE_TTL):
        return {"status": "already_posted"}
    from organizations.models import Organization
    from .founder_test_orgs import test_organization_ids
    test_ids = test_organization_ids()
    index = [(organization_id, receipts) for organization_id, receipts in _receipt_index()
             if organization_id not in test_ids]
    problems = with_founder_steps(open_problems(index, now=now, workflows=receipt_workflows(index)))
    domains = dict(Organization.objects.filter(pk__in={item["organization_id"] for item in problems})
                   .values_list("pk", "domain"))
    sent, _message_id = _post(channel, summary_text(problems, domains, now=now), str(uuid5(NAMESPACE_URL, key)))
    if not sent:
        cache.delete(key)
        return {"status": "retry", "open": len(problems)}
    return {"status": "posted", "open": len(problems)}
