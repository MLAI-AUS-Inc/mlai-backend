"""Read and aggregate the admin-only startup inventory."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from content_factory.founder_stuck_alerts import stuck_conditions_by_organization
from content_factory.founder_test_orgs import test_organization_ids
from content_factory.staff_console import _latest_runs, startup_row
from organizations.models import Organization
from vibe_raising.registration import company_is_verified

from . import portfolio_evidence as evidence
from .models import VibeRaisingCompany
from .portfolio_models import PortfolioAssignment, PortfolioBlocker, PortfolioFollowUp, PortfolioInteraction, PortfolioWeek

PAGE_SIZE = 50
QUEUES = ("mlai", "founder", "falling", "new", "momentum")
CATEGORIES = ("customers", "funding", "product_tech", "team", "marketing", "admin", "other")
CLASSIFICATIONS = ("open", "test", "closed", "provisional", "unmapped", "review")
ACTIONS = {
    "mlai": "Review the current troubleshooting issue",
    "founder": "Follow up on the outstanding request",
    "falling": "Check in with the founder",
    "new": "Welcome the founder",
    "momentum": "Recognise their progress",
}


def mapping(value):
    return value if isinstance(value, dict) else {}


def canonical(companies):
    return next((company for company in companies if company.membership_policy == company.SHARED_ACCESS),
                next((company for company in companies if company.closed_at is None), companies[0] if companies else None))


def safe_logo(raw):
    try:
        parts = urlsplit(raw or "")
        if parts.scheme == "https" and parts.hostname and parts.username is None and parts.password is None:
            return raw
    except (TypeError, ValueError):
        pass
    return None


def local_day(now):
    return now.astimezone(evidence.MELBOURNE).date()


def milestone_payload(first, *, complete):
    return {
        kind: {
            "state": "reached" if kind in first else ("pending" if kind in complete else "unknown"),
            "at": first[kind].isoformat() if first.get(kind) is not None else None,
        }
        for kind in evidence.MILESTONES
    }


def _time(raw):
    try:
        parsed = parse_datetime(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    return parsed if parsed and timezone.is_aware(parsed) else None


def population():
    """Include every organisation and every saved company without an organisation."""
    companies = list(VibeRaisingCompany.objects.select_related("profile__user").order_by("created_at", "pk"))
    orgs = list(Organization.objects.select_related(
        "startup_profile", "content_config", "content_config__website_connection", "billing_user",
    ).order_by("pk"))
    by_org = defaultdict(list)
    unlinked = []
    for company in companies:
        if company.organization_id is None:
            unlinked.append(company)
        else:
            by_org[company.organization_id].append(company)
    configured_fixtures = set(part.strip().lower() for part in getattr(settings, "STARTUP_PORTFOLIO_TEST_COMPANY_IDS", "").split(","))
    configured_reviews = set(part.strip() for part in getattr(settings, "STARTUP_PORTFOLIO_REVIEW_ORGANIZATION_IDS", "").split(","))
    tests = test_organization_ids()
    rows = []
    for org, aliases in [(org, by_org[org.pk]) for org in orgs] + [(None, [company]) for company in unlinked]:
        company = canonical(aliases)
        org_id = org.pk if org else None
        strategy = mapping(getattr(getattr(org, "content_config", None), "pillar_strategy", {}))
        if org_id in tests or any(str(alias.pk) in configured_fixtures for alias in aliases):
            classification = "test"
        elif str(org_id) in configured_reviews:
            classification = "review"
        elif mapping(strategy.get("startup_profile_details")).get("researchDraft") is True:
            classification = "provisional"
        elif not org or not company:
            classification = "unmapped"
        else:
            classification = "closed" if company.closed_at else "open"
        rows.append((org, company, aliases, classification, strategy))
    return rows, companies


def _active_periods(as_of, events, cached, *, complete=False):
    today = local_day(as_of)
    current = evidence.week_start(today)
    periods = []
    for offset in range(11, -1, -1):
        week = current - timedelta(weeks=offset)
        end = as_of if offset == 0 else datetime.combine(
            week + timedelta(days=7), time.min, evidence.MELBOURNE,
        ) - timedelta(microseconds=1)
        observation = cached.get(week) if offset else None
        periods.append((week, observation or evidence.engagement(events, end, complete=complete and offset == 0)))
    return periods


def _queues(row, incident, week, now):
    if row["classification"] != "open":
        return []
    result = []
    escalation = (incident or {}).get("escalation")
    if escalation:
        since = _time(escalation.get("since"))
        if since:
            ours = escalation["waitingOn"] == "mlai"
            if ours or now - since >= timedelta(days=7):
                key = "mlai" if ours else "founder"
                result.append((key, since, f"{key}:{since.isoformat()}"))
    activity = row["engagement"]["lastActivity"]
    if activity:
        latest = _time(activity["at"])
        if latest:
            cutoff = local_day(latest) + timedelta(days=35)
            ago = (local_day(now) - cutoff).days
            # A falling queue requires comparable source coverage.
            if 0 <= ago < 7 and row["engagement"]["coverage"] == "observed":
                result.append(("falling", datetime.combine(cutoff, time.min, evidence.MELBOURNE), f"falling:{cutoff}"))
    added = _time(row["addedAt"])
    if local_day(added) >= week:
        result.append(("new", added, f"new:{week}"))
    new_milestones = sum(
        value["at"] is not None and local_day(_time(value["at"])) >= week
        for value in row["milestones"].values()
    )
    if new_milestones >= 2:
        result.append(("momentum", added, f"momentum:{week}"))
    return result


def _mentor_needs(intervals, now):
    from mentoring.models import MentorSession
    from mentoring.service import session_brief_answers

    result = {}
    recent = MentorSession.objects.filter(
        founder_id__in=intervals, requested_at__range=(now - timedelta(days=90), now),
    ).exclude(status__in=(MentorSession.STATUS_EXPIRED, MentorSession.STATUS_CANCELLED)).order_by("-requested_at", "-pk")
    for session in recent:
        org_id = evidence.attributed_org(intervals, session.founder_id, session.requested_at)
        if not org_id or org_id in result:
            continue
        text = session.brief_struggle.strip()
        if not text:
            for answer in session_brief_answers(session):
                question = str(answer.get("question", "")).casefold()
                if any(word in question for word in ("struggl", "challenge", "blocker")):
                    text = str(answer.get("answer", "")).strip()
                    if text:
                        break
        if text:
            result[org_id] = {"category": "other", "source": "mentoring",
                              "at": session.requested_at.isoformat(), "text": text[:1000]}
    return result


def load(*, now=None, details=False, community=None, mentoring_access=False):
    """Return inventory entries with batched evidence, staff state and safe metadata."""
    now = now or timezone.now()
    entries, companies = population()
    ids = {org.pk for org, *_ in entries if org}
    intervals, active, first_team = evidence.membership_evidence(companies)
    first, events, published = evidence.load_evidence(ids, intervals, now=now)
    complete_ids = set()
    if community is not None:
        observed, complete_ids = community(intervals, now)
        for org_id, observations in observed.items():
            events[org_id].extend(observations)
    live_ids = [org.pk for org, _, _, state, _ in entries if org and state == "open"]
    live_orgs = [org for org, _, _, state, _ in entries if org and state == "open"]
    stops = stuck_conditions_by_organization(live_ids, now=now)
    runs = _latest_runs(live_orgs)
    assignments = {item.organization_id: item for item in PortfolioAssignment.objects.select_related("assignee")}
    followups = {(item.organization_id, item.episode): item for item in PortfolioFollowUp.objects.all()}
    contacts = {}
    for org_id, channel, at in PortfolioInteraction.objects.filter(kind__in=("contact", "reminder")).order_by(
        "-occurred_at", "-pk",
    ).values_list("organization_id", "channel", "occurred_at"):
        contacts.setdefault(org_id, {"channel": channel, "at": at.isoformat()})
    needs = {}
    for item in PortfolioBlocker.objects.filter(updated_at__lte=now).order_by("-updated_at", "-pk"):
        needs.setdefault(item.organization_id, item)
    mentor_needs = _mentor_needs(intervals, now) if mentoring_access else {}
    weeks = defaultdict(dict)
    first_week = evidence.week_start(local_day(now)) - timedelta(weeks=11)
    for item in PortfolioWeek.objects.filter(version=evidence.VERSION, week__gte=first_week):
        weeks[item.organization_id][item.week] = item.evidence

    rows = []
    for org, company, aliases, classification, strategy in entries:
        if company and company.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
            founder = company.profile.user if company.profile_id and company.profile.user_id in active[company.pk] else None
        else:
            owners = {item.profile.user_id: item.profile.user for item in aliases if item.profile_id and item.profile.user.is_active}
            founder = next(iter(owners.values())) if len(owners) == 1 else None
        org_id = org.pk if org else None
        added = min((item.created_at for item in aliases), default=org.created_at if org else None)
        if added > now:
            continue
        domain = (company.domain if company and company.domain else getattr(org, "domain", None))
        if not domain or domain.lower().endswith(".invalid"):
            domain = None
        branding = mapping(strategy.get("startup_branding"))
        logo = branding.get("avatarUrl", company.avatar_url if company else None)
        milestone = dict(first[org_id])
        confirmed = _time(mapping(strategy.get("founder_first_profile")).get("confirmedAt"))
        if confirmed and confirmed <= now:
            milestone["profile"] = confirmed
        if company and company_is_verified(company) and company.abr_verified_at <= now:
            milestone["abn"] = company.abr_verified_at
        admitted = first_team.get(company.pk) if company else None
        if admitted and admitted <= now:
            milestone["team"] = admitted
        completeness = {"abn", "website", "article", "pulse"} if company and org else set()
        if company and company.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
            completeness.add("team")

        direct = list(events[org_id])
        direct.extend(evidence.Evidence(kind, kind, at, label) for kind, label in (
            ("profile", "Profile confirmed"), ("abn", "ABN verified"), ("team", "Teammate joined"),
        ) if (at := milestone.get(kind)) is not None)
        direct.sort(key=lambda action: (action.at, action.kind, action.key), reverse=True)
        periods = _active_periods(now, direct, weeks[org_id], complete=org_id in complete_ids)
        current_week = periods[-1][0]
        cached_current = weeks[org_id].get(current_week)
        coverage_now = _time((cached_current or {}).get("observedAt"))
        if community is None and coverage_now and timedelta(0) <= now - coverage_now < timedelta(hours=30):
            current = periods[-1][1]
            if (current.get("lastActivity") or {}).get("at", "") <= (cached_current.get("lastActivity") or {}).get("at", ""):
                periods[-1] = (current_week, cached_current)
        assignment = assignments.get(org_id)
        answer = needs.get(org_id)
        need = None
        if answer and (answer.category or answer.text):
            need = {"category": answer.category, "source": "pulse", "at": answer.updated_at.isoformat()}
            if details:
                need["text"] = answer.text
        elif org_id in mentor_needs:
            need = dict(mentor_needs[org_id])
            if not details:
                need.pop("text")
        row = {
            "id": f"org-{org_id}" if org else f"company-{company.pk}",
            "organizationId": org_id, "companyId": str(company.pk) if company else None,
            "name": org.name if org else company.name, "domain": domain, "logoUrl": safe_logo(logo),
            "classification": classification, "duplicateCompanies": max(0, len(aliases) - 1),
            "addedAt": added.isoformat(), "stage": getattr(getattr(org, "startup_profile", None), "stage", "") or None,
            "founder": (founder.full_name or founder.email) if founder else None,
            "teamSize": len(active[company.pk]) if company and (founder or company.membership_policy == company.SHARED_ACCESS) else None,
            "milestones": milestone_payload(milestone, complete=completeness),
            "engagement": periods[-1][1],
            "trend": [
                {"week": week.isoformat(), "score": observation["score"], "status": observation["status"]}
                for week, observation in periods if week + timedelta(days=6) >= local_day(added)
            ],
            "pulseMonths": sorted(published[org_id], reverse=True),
            "staffOwner": {"id": assignment.assignee_id, "name": assignment.assignee.full_name or assignment.assignee.email}
            if assignment and assignment.assignee and assignment.assignee.is_active else None,
            "assignmentVersion": assignment.version if assignment else 0,
            "lastContact": contacts.get(org_id),
            "need": need,
            "_keywords": [item.name for item in aliases] + ([founder.email] if founder else []),
            "_closed": company.closed_at if company else None,
            "_first": milestone,
        }
        run = runs.get(org_id)
        incident = startup_row(org, None, run, now=now, stuck=stops.get(org_id, ())) if run or org_id in stops else None
        queues = []
        for key, since, episode in _queues(row, incident, evidence.week_start(local_day(now)), now):
            state = followups.get((org_id, episode))
            if state and (state.state == "done" or (state.snoozed_until and state.snoozed_until > now)):
                continue
            queues.append({"key": key, "since": since.isoformat(), "episode": episode, "version": state.version if state else 0})
        row["queues"] = queues
        if queues:
            row["nextAction"] = ACTIONS[queues[0]["key"]]
        elif row["need"] and classification == "open":
            row["nextAction"] = "Review the founder’s blocker"
        else:
            row["nextAction"] = None
        if details:
            row["_events"] = direct
        rows.append(row)
    return rows


def public_row(row):
    return {key: value for key, value in row.items() if not key.startswith("_")}


def outcome_at_30_days(row, milestone, today):
    added = local_day(_time(row["addedAt"]))
    finish = added + timedelta(days=30)
    if finish > today:
        return "immature"
    first = row["_first"].get(milestone)
    if first is not None and local_day(first) <= finish:
        return "reached"
    if row["milestones"][milestone]["state"] == "unknown" or (milestone in row["_first"] and first is None):
        return "unknown"
    return "missed"


def eligible_on(row, day):
    return row["classification"] in {"open", "closed"} and (
        not row["_closed"] or local_day(row["_closed"]) > day
    )


def filtered(rows, params, *, now):
    query = str(params.get("q", "")).strip()[:200].casefold()
    start = date.fromisoformat(params["addedFrom"]) if params.get("addedFrom") else None
    end = date.fromisoformat(params["addedTo"]) if params.get("addedTo") else None
    month = params.get("month")
    pulse = params.get("pulseStatus")
    results = []
    week = date.fromisoformat(params["week"]) if params.get("week") else None
    cohort = params.get("cohort")
    milestone = params.get("milestone", "pulse")
    if milestone not in evidence.MILESTONES:
        raise ValueError("Invalid milestone")
    for row in rows:
        fields = [row["name"], row["domain"], row["founder"], *row["_keywords"]]
        if query and not any(query in field.casefold() for field in fields if field):
            continue
        day = local_day(_time(row["addedAt"]))
        if (start and day < start) or (end and day > end):
            continue
        band = row["engagement"]["status"]
        if week:
            point = next((item for item in row["trend"] if item["week"] == week.isoformat()), None)
            if not point or not eligible_on(row, min(week + timedelta(days=6), local_day(now))):
                continue
            band = point["status"]
        if cohort:
            if row["classification"] not in {"open", "closed"} or day.strftime("%Y-%m") != cohort:
                continue
            if params.get("outcome") and outcome_at_30_days(row, milestone, local_day(now)) != params["outcome"]:
                continue
        for key, value in (
            ("classification", row["classification"]), ("stage", row["stage"]),
            ("engagement", band), ("need", (row["need"] or {}).get("category")),
            ("owner", str((row["staffOwner"] or {}).get("id", ""))),
        ):
            if params.get(key) and params[key] != value:
                break
        else:
            if month and pulse and (month in row["pulseMonths"]) != (pulse == "published"):
                continue
            results.append(row)
    return results


def list_page(params, *, actor, mentoring_access=False):
    filters = {key: params.get(key) for key in params if key != "cursor"}
    cursor = params.get("cursor")
    now = timezone.now()
    if cursor:
        mark = signing.loads(cursor, salt="startup-portfolio", max_age=1800)
        if filters != mark["filters"] or actor.pk != mark["actor"]:
            raise ValueError("Mismatched page")
        now = _time(mark["asOf"])
    inventory = load(now=now, mentoring_access=mentoring_access)
    rows = filtered(inventory, filters, now=now)
    counts = Counter(item["key"] for row in rows for item in row["queues"])
    attention = sum(any(item["key"] in QUEUES[:3] for item in row["queues"]) for row in rows)
    stages = sorted({row["stage"] for row in inventory if row["stage"]})
    needs = sorted({row["need"]["category"] for row in inventory if row["need"] and row["need"]["category"]})
    owners = {
        row["staffOwner"]["id"]: row["staffOwner"]
        for row in inventory if row["staffOwner"]
    }
    if queue := filters.get("queue"):
        rows = [row for row in rows if any(item["key"] == queue for item in row["queues"])]
    sort = filters.get("sort")

    def order(row):
        added = -_time(row["addedAt"]).timestamp()
        if sort == "name":
            return (row["name"].casefold(), row["id"])
        if sort == "newest":
            return (added, row["id"])
        if sort == "active":
            active = _time((row["engagement"]["lastActivity"] or {}).get("at"))
            return (-active.timestamp() if active else 0, added, row["id"])
        primary = row["queues"][0] if row["queues"] else None
        return (QUEUES.index(primary["key"]) if primary else len(QUEUES),
                primary["since"] if primary else "", added, row["id"])

    total = len(rows)
    rows.sort(key=order)
    if cursor:
        bound = tuple(mark["after"])
        rows = [row for row in rows if order(row) > bound]
    page = rows[:PAGE_SIZE]
    next_page = signing.dumps(
        {"after": order(page[-1]), "filters": filters, "actor": actor.pk, "asOf": now.isoformat()},
        salt="startup-portfolio", compress=True,
    ) if len(rows) > PAGE_SIZE else None
    public = [public_row(row) for row in page]
    if week := filters.get("week"):
        for row in public:
            point = next(item for item in row["trend"] if item["week"] == week)
            row["engagement"] = {
                **row["engagement"], "status": point["status"], "score": point["score"],
            }
    return {
        "results": public,
        "next": next_page, "total": total, "queueCounts": dict(counts), "attention": attention,
        "stages": stages, "needs": needs, "owners": sorted(owners.values(), key=lambda person: person["name"].casefold()),
        "asOf": now.isoformat(),
    }


def detail(org_id, *, mentoring_access=False):
    row = next((row for row in load(details=True, mentoring_access=mentoring_access) if row["organizationId"] == org_id), None)
    if row is None:
        raise Organization.DoesNotExist
    return row


def timeline(row, *, before=None, kind=None):
    own = [
        {"kind": item.kind, "id": str(item.key), "at": item.occurred_at.isoformat(),
         "label": item.kind.replace("_", " ").capitalize(),
         "text": item.text, "channel": item.channel,
         "actor": (item.actor.full_name or item.actor.email) if item.actor else None}
        for item in PortfolioInteraction.objects.filter(organization_id=row["organizationId"]).select_related("actor")
    ]
    items = own + [event.payload() for event in row["_events"]]
    items.append({"kind": "startup", "id": row["id"], "at": row["addedAt"], "label": "Startup added"})
    if kind:
        items = [item for item in items if item["kind"] == kind]
    items.sort(key=lambda item: (_time(item["at"]), item["kind"], item["id"]), reverse=True)
    salt = f"portfolio-timeline-{row['organizationId']}-{kind or 'all'}"
    if before:
        cutoff_at, cutoff_kind, cutoff_id = signing.loads(before, salt=salt, max_age=3600)
        cutoff = (_time(cutoff_at), cutoff_kind, cutoff_id)
        items = [item for item in items if (_time(item["at"]), item["kind"], item["id"]) < cutoff]
    next_page = None
    if len(items) > PAGE_SIZE:
        last = items[PAGE_SIZE - 1]
        next_page = signing.dumps([last["at"], last["kind"], last["id"]], salt=salt)
    return {"results": items[:PAGE_SIZE], "next": next_page}


def trends(*, now=None, milestone="pulse"):
    if milestone not in evidence.MILESTONES:
        raise ValueError("Invalid milestone")
    now = now or timezone.now()
    rows = [row for row in load(now=now) if row["classification"] in {"open", "closed"}]
    since = evidence.week_start(local_day(now)) - timedelta(weeks=11)
    weekly = []
    for offset in range(12):
        week = since + timedelta(weeks=offset)
        final_day = min(week + timedelta(days=6), local_day(now))
        statuses = Counter()
        for row in rows:
            if not eligible_on(row, final_day):
                continue
            match = next((point for point in row["trend"] if point["week"] == week.isoformat()), None)
            if match:
                statuses[match["status"]] += 1
        weekly.append({"week": week.isoformat(), "counts": dict(statuses), "total": sum(statuses.values()), "partial": offset == 11})
    observed_stages = defaultdict(dict)
    for record in PortfolioWeek.objects.filter(
        organization_id__in={row["organizationId"] for row in rows},
        week__gte=since - timedelta(days=7), version=evidence.VERSION,
    ).values_list("organization_id", "week", "evidence"):
        org_id, week, proof = record
        if proof.get("observedAt") and proof.get("stage"):
            observed_stages[week][org_id] = proof["stage"]
    for bucket in weekly:
        week = date.fromisoformat(bucket["week"])
        current, prior = observed_stages[week], observed_stages[week - timedelta(days=7)]
        comparable = current.keys() & prior.keys()
        bucket["stageChanges"] = sum(prior[org] != current[org] for org in comparable) if comparable else None
    cohorts = defaultdict(Counter)
    cohort_stages = defaultdict(Counter)
    for row in rows:
        added = local_day(_time(row["addedAt"]))
        key = added.strftime("%Y-%m")
        bucket = cohorts[key]
        bucket["total"] += 1
        cohort_stages[key][row["stage"] or "Stage not provided"] += 1
        bucket[outcome_at_30_days(row, milestone, local_day(now))] += 1
    month = local_day(now).replace(day=1)
    current_ids = {row["organizationId"] for row in rows if eligible_on(row, local_day(now))}
    from startup_updates.models import StartupMetricObservation
    reporting = StartupMetricObservation.objects.filter(
        organization_id__in=current_ids, period_month=month, observed_at__lte=now, value_number__isnull=False,
    ).order_by().values("organization_id").distinct().count()
    period = month.strftime("%Y-%m")
    return {
        "weekly": weekly,
        "pulse": {"month": period, "eligible": len(current_ids), "reportedMetric": reporting,
                  "published": sum(period in row["pulseMonths"] for row in rows if row["organizationId"] in current_ids)},
        "cohorts": [{"month": key, **cohorts[key], "stages": dict(cohort_stages[key])}
                    for key in sorted(cohorts)[-12:]],
        "version": evidence.VERSION,
    }
