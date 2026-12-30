"""Dated, organisation-scoped evidence used by the staff portfolio."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.db.models.functions import Coalesce

from content_factory.models import ArticlePublishStatus, WrittenArticle
from content_factory.website_models import WebsiteConnection
from crm.engagement_scoring import recency_weight
from crm.models import EventRegistration
from mentoring.models import MentorSession
from roo.models import CoworkingBooking, MeetingRoomBooking, RewardRedemption
from startup_updates.models import MonthlyUpdateDraft
from website_adapter.models import WebsiteJob

from .models import StartupMembership, StartupMembershipEvent

MELBOURNE = ZoneInfo("Australia/Melbourne")
VERSION = "startup-observed-v1"
MILESTONES = ("profile", "abn", "team", "website", "article", "pulse", "mentor", "event")
WEIGHTS = {
    "article": (20, 40), "pulse": (20, 40), "mentor": (20, 40),
    "event": (20, 60), "booking": (5, 15), "slack": (5, 50), "login": (5, 5), "roo": (5, 15), "profile": (5, 5),
}


@dataclass(frozen=True)
class Evidence:
    kind: str
    key: str
    at: datetime
    label: str
    period: str = ""

    def payload(self):
        return {"kind": self.kind, "id": self.key, "at": self.at.isoformat(), "label": self.label}


def week_start(day):
    return day - timedelta(days=day.weekday())


def add_first(target, kind, at):
    if kind not in target or (at is not None and (target[kind] is None or at < target[kind])):
        target[kind] = at


def membership_evidence(companies):
    """Build time-qualified membership intervals, including competing startup links."""
    intervals = defaultdict(list)
    active = defaultdict(set)
    first_team = {}
    by_id = {company.pk: company for company in companies}
    history = defaultdict(list)
    for event in StartupMembershipEvent.objects.filter(
        company_id__in=by_id, kind__in=("joined", "removed", "rejoined"), subject_id__isnull=False,
    ).order_by("created_at", "pk").values_list("company_id", "subject_id", "kind", "created_at"):
        company_id, user_id, kind, at = event
        history[company_id, user_id].append((kind, at))

    rows = StartupMembership.objects.filter(company_id__in=by_id).values_list(
        "company_id", "user_id", "joined_at", "removed_at", "user__is_active",
    )
    seen = set()
    for company_id, user_id, joined, removed, user_active in rows:
        company = by_id[company_id]
        seen.add((company_id, user_id))
        if removed is None and user_active and company.closed_at is None:
            active[company_id].add(user_id)
        if company.profile_id and user_id != company.profile.user_id:
            candidates = [at for kind, at in history[company_id, user_id] if kind in {"joined", "rejoined"}]
            add_first(first_team, company_id, min(candidates, default=joined))
        end = removed or company.closed_at
        intervals[user_id].append((company.organization_id, joined, end))
        start = None
        for kind, at in history[company_id, user_id]:
            if kind in {"joined", "rejoined"}:
                start = at
            elif start is not None and start < at:
                intervals[user_id].append((company.organization_id, start, at))
                start = None

    for company in companies:
        if company.membership_policy != company.LEGACY_ACCESS or not company.profile_id:
            continue
        user_id = company.profile.user_id
        if (company.pk, user_id) not in seen:
            intervals[user_id].append((company.organization_id, company.created_at, company.closed_at))
            if company.closed_at is None and company.profile.user.is_active:
                active[company.pk].add(user_id)
    return intervals, active, first_team


def attributed_org(intervals, user_id, at):
    if at is None:
        return None
    matches = {org for org, start, end in intervals.get(user_id, ()) if start <= at and (end is None or at < end)}
    return next(iter(matches)) if len(matches) == 1 else None


def load_evidence(organization_ids, intervals, *, now):
    """Batch the first-party and verified member evidence without account text."""
    first = defaultdict(dict)
    actions = defaultdict(list)
    published_periods = defaultdict(set)

    def record(org_id, kind, key, at, label, *, period=""):
        if at is not None and at > now:
            return
        if kind in MILESTONES:
            add_first(first[org_id], kind, at)
        if at is not None:
            actions[org_id].append(Evidence(kind, str(key), at, label, period))

    # A website from before keeps the day it was verified then. Any other counts from the day it was connected.
    websites = {}
    verified_before = WebsiteConnection.objects.filter(
        organization_id__in=organization_ids, last_verified_at__isnull=False,
    ).exclude(github_repo="").values_list("organization_id", "pk", "last_verified_at")
    connected = WebsiteJob.objects.filter(
        connection__organization_id__in=organization_ids, kind=WebsiteJob.CONNECT, state=WebsiteJob.DONE, ended_at__isnull=False,
    ).values_list("connection__organization_id", "connection_id", "ended_at")
    for org_id, pk, at in (*verified_before, *connected):
        websites[org_id, pk] = min(at, websites.get((org_id, pk), at))
    for (org_id, pk), at in websites.items():
        record(org_id, "website", pk, at, "Website verified")

    for org_id, pk, at in WrittenArticle.objects.filter(
        organization_id__in=organization_ids, publish_status=ArticlePublishStatus.LIVE,
    ).exclude(live_url__isnull=True).exclude(live_url="").values_list("organization_id", "pk", "live_verified_at"):
        record(org_id, "article", pk, at, "Article went live")

    pulse = MonthlyUpdateDraft.objects.filter(organization_id__in=organization_ids, published_at__isnull=False)
    pulse = pulse.annotate(first_at=Coalesce("first_published_at", "published_at"))
    seen = set()
    for org_id, month, at in pulse.order_by("first_at", "pk").values_list("organization_id", "month", "first_at"):
        key = (org_id, month)
        if key in seen or at > now:
            continue
        seen.add(key)
        period = month.strftime("%Y-%m")
        published_periods[org_id].add(period)
        record(org_id, "pulse", period, at, "Pulse published", period=period)

    if intervals:
        users = list(intervals)
        sessions = MentorSession.objects.filter(
            founder_id__in=users, status=MentorSession.STATUS_COMPLETED, ends_at__lte=now,
        ).exclude(feedback__rating="no_show")
        for user_id, pk, at in sessions.values_list("founder_id", "pk", "ends_at"):
            org_id = attributed_org(intervals, user_id, at)
            if org_id in organization_ids:
                record(org_id, "mentor", pk, at, "Mentoring booking completed")
        verified = {
            address.casefold(): (user_id, at) for user_id, address, at in get_user_model().objects.filter(
                pk__in=users, email_verified_at__isnull=False,
            ).values_list("pk", "email", "email_verified_at")
        }
        registrations = EventRegistration.objects.filter(
            Q(contact__user_id__in=users) | Q(contact__user_id__isnull=True, contact__email__in=verified),
            checked_in_at__lte=now, removed_at__isnull=True,
        ).order_by("checked_in_at", "pk")
        checked_in = set()
        for user_id, address, pk, at in registrations.values_list(
            "contact__user_id", "contact__email", "event_id", "checked_in_at",
        ):
            if user_id is None and address.casefold() in verified:
                possible_id, email_verified_at = verified[address.casefold()]
                if email_verified_at <= at:
                    user_id = possible_id
            org_id = attributed_org(intervals, user_id, at)
            key = (org_id, pk)
            if org_id in organization_ids and key not in checked_in:
                checked_in.add(key)
                record(org_id, "event", pk, at, "Event check-in")
        booking_window = now - timedelta(days=270)
        for model, label in ((CoworkingBooking, "Coworking booked"), (MeetingRoomBooking, "Meeting room booked")):
            bookings = model.objects.filter(user_id__in=users, status="booked", created_at__range=(booking_window, now))
            for user_id, pk, at in bookings.values_list("user_id", "pk", "created_at"):
                org_id = attributed_org(intervals, user_id, at)
                if org_id in organization_ids:
                    record(org_id, "booking", pk, at, label)

        redemptions = RewardRedemption.objects.filter(
            user_id__in=users, requested_at__range=(booking_window, now),
            status__in=("approved", "fulfilled"), ledger_entry__kind="SPEND",
            ledger_entry__source="MERCH", ledger_entry__reference_type="REWARD_REDEMPTION",
        ).exclude(reward__code="EVENT_TICKET")
        for user_id, pk, at in redemptions.values_list("user_id", "pk", "requested_at"):
            org_id = attributed_org(intervals, user_id, at)
            if org_id in organization_ids:
                record(org_id, "roo", pk, at, "Roo reward redeemed")

    for events in actions.values():
        events.sort(key=lambda item: (item.at, item.kind, item.key), reverse=True)
    return first, actions, published_periods


def engagement(events, as_of, *, complete=False):
    """Rate positive evidence, retaining uncertainty when sources are incomplete."""
    day = as_of.astimezone(MELBOURNE).date()
    most_recent = next((item for item in events if item.at <= as_of and item.kind in WEIGHTS and item.kind != "login"), None)
    age = (day - most_recent.at.astimezone(MELBOURNE).date()).days if most_recent else None
    if age is not None and age < 35:
        band = "active"
    elif age is None:
        band = "never_started" if complete else "insufficient_history"
    else:
        band = "cooling" if age < 63 else "quiet"
    totals = defaultdict(float)
    seen = set()
    for item in events:
        if item.at > as_of or item.kind not in WEIGHTS:
            continue
        local = item.at.astimezone(MELBOURNE).date()
        key = (item.kind, local if item.kind in {"booking", "slack", "roo"} else item.key)
        if key not in seen:
            seen.add(key)
            totals[item.kind] += WEIGHTS[item.kind][0] * recency_weight((day - local).days)
    score = min(100, sum(min(WEIGHTS[kind][1], value) for kind, value in totals.items()))
    return {
        "status": band, "score": round(score, 2) if score or complete else None,
        "lastActivity": most_recent.payload() if most_recent else None,
        "coverage": "observed" if complete else "partial",
    }
