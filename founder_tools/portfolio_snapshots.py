"""Refresh observed startup activity outside the portfolio request path."""

from collections import defaultdict
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from crm.engagement_sources import collect_activity
from crm.models import Contact

from . import portfolio, portfolio_evidence as evidence
from .portfolio_models import PortfolioWeek


def community_evidence(intervals, now):
    contacts = list(Contact.objects.filter(user_id__in=intervals, user__is_active=True).select_related("user"))
    # The CRM source adapter joins exact primary email addresses.
    contacts = [item for item in contacts if item.email == item.user.email.strip().lower()]
    observations = collect_activity(contacts, as_of=now)
    sources = observations["coverage"]
    complete = all(sources.get(source, {}).get("status") == "available" for source in ("slack", "luma"))
    covered = set()
    by_org = defaultdict(list)
    for contact in contacts:
        current = evidence.attributed_org(intervals, contact.user_id, now)
        if current:
            covered.add(current)
        for item in observations["activities"].get(contact.email, []):
            if item.kind not in {"app_login", "slack_message"} or not isinstance(item.occurred_at, (datetime, str)):
                continue
            value = item.occurred_at
            at = portfolio._time(value) if isinstance(value, str) else value
            org = evidence.attributed_org(intervals, contact.user_id, at)
            if org and at <= now:
                label = "Public community contribution" if item.kind == "slack_message" else "Account sign-in"
                kind = "slack" if item.kind == "slack_message" else "login"
                by_org[org].append(evidence.Evidence(kind, item.event_id, at, label))
    contact_ids = {contact.user_id for contact in contacts}
    missing = {
        org for user_id in set(intervals) - contact_ids
        if (org := evidence.attributed_org(intervals, user_id, now))
    }
    return by_org, covered - missing if complete else set()


def refresh(*, now=None, dry_run=False):
    now = now or timezone.now()
    rows = portfolio.load(now=now, details=True, community=community_evidence)
    current_week = evidence.week_start(portfolio.local_day(now))
    count = 0
    for row in rows:
        if row["classification"] not in {"open", "closed"}:
            continue
        org_id = row["organizationId"]
        for point in row["trend"]:
            week = datetime.fromisoformat(point["week"]).date()
            if week == current_week:
                payload = {**row["engagement"], "observedAt": now.isoformat(), "stage": row["stage"]}
            else:
                # Earlier weeks are positively evidenced only. A current CRM
                # refresh cannot establish which prior weeks had good coverage.
                until = datetime.combine(week + timedelta(days=7), time.min, evidence.MELBOURNE) - timedelta(microseconds=1)
                payload = evidence.engagement(row["_events"], until)
            if not dry_run:
                slot = PortfolioWeek.objects.filter(organization_id=org_id, week=week, version=evidence.VERSION)
                if week < current_week and slot.filter(evidence__observedAt__isnull=False).exists():
                    continue
                PortfolioWeek.objects.update_or_create(
                    organization_id=org_id, week=week, version=evidence.VERSION, defaults={"evidence": payload},
                )
            count += 1
    return {"status": "preview" if dry_run else "completed", "weeks": count}


def scheduled_refresh():
    if not getattr(settings, "STARTUP_PORTFOLIO_SNAPSHOTS_ENABLED", False):
        return {"status": "disabled"}
    key = f"startup-portfolio:weeks:{portfolio.local_day(timezone.now())}"
    if not cache.add(key, True, 90000):
        return {"status": "already_run"}
    try:
        return refresh()
    except Exception:
        cache.delete(key)
        raise
