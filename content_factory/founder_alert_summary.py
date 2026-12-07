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
CACHE_TTL = 60 * 60 * 36
MAX_LINES = 40
# Who acts next, by alert reason. Everything else is ours.
FOUNDER_REASONS = frozenset({"your_turn_72h", "ask_waiting", "domain_claim_disputed", "join_request_unanswered"})
PRODUCT_LABELS = {"monthly_update": "Monthly update", "website": "Website", "articles": "Articles",
                  "startup": "Startup"}


def open_problems(index, *, now) -> list[dict]:
    """Each open problem from the receipt index, oldest first.

    ``index`` is ``[(organization_id, {alert_id: receipt})]``. A problem is a
    sent top-level receipt (no ``thread_ts``) younger than the incident window
    that has not been resolved; its thread is every receipt sent with
    ``thread_ts`` equal to its message id.
    """
    from .founder_journey_alerts import INCIDENT_WINDOW, _timestamp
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
                "product": receipt.get("product") or "startup",
                "reason": receipt.get("alert_reason") or "",
                "started": started,
                "updates_today": len(latest),
                "new": now - started <= timedelta(days=1),
                "owner": "founder" if reasons[-1] in FOUNDER_REASONS else "MLAI",
                "acknowledged": bool(receipt.get("acknowledged_at")),
            })
    return sorted(problems, key=lambda item: item["started"])


def summary_text(problems, domains, *, now) -> str:
    """The Slack message: a headline, then one line per problem."""
    if not problems:
        return "Founder problems, 9 am: nothing open. No founder has been stuck in the last 7 days."
    new = sum(problem["new"] for problem in problems)
    ours = sum(problem["owner"] == "MLAI" for problem in problems)
    lines = [f"Founder problems, 9 am: {len(problems)} open, {new} new since yesterday, {ours} waiting on MLAI."]
    for problem in problems[:MAX_LINES]:
        hours = int((now - problem["started"]).total_seconds() // 3600)
        age = f"{hours} h" if hours < 48 else f"{hours // 24} days"
        domain = domains.get(problem["organization_id"]) or f"org {problem['organization_id']}"
        parts = [f"• {domain}: {PRODUCT_LABELS.get(problem['product'], problem['product'])}, open {age},",
                 f"waiting on {problem['owner']} ({problem['reason']})."]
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
    problems = open_problems(index, now=now)
    domains = dict(Organization.objects.filter(pk__in={item["organization_id"] for item in problems})
                   .values_list("pk", "domain"))
    sent, _message_id = _post(channel, summary_text(problems, domains, now=now), str(uuid5(NAMESPACE_URL, key)))
    if not sent:
        cache.delete(key)
        return {"status": "retry", "open": len(problems)}
    return {"status": "posted", "open": len(problems)}
