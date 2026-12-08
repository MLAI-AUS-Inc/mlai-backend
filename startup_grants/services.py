"""Daily grants scan: pick 1-2 startups, research, cross-match, post as Roo.

Each scheduler tick does at most one short step (submit or poll an OpenAI
background response, then post), so the shared scheduler loop is never held
while research runs. Switches: STARTUP_GRANTS_ENABLED runs the scan;
STARTUP_GRANTS_SLACK_POST_ENABLED lets it post. With posting off each run ends
"ready" with its preview in Django admin.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import logic
from .models import GrantScanRun

logger = logging.getLogger("startup_grants")

MAX_MATCH_CANDIDATES = 80
URL_CHECK_TIMEOUT_SECONDS = 6
DEAD_URL_STATUSES = {404, 410}


def _setting(name, default):
    return getattr(settings, name, default)


def _local_now(now: datetime | None = None) -> datetime:
    return (now or timezone.now()).astimezone(ZoneInfo(_setting("STARTUP_GRANTS_SCHEDULE_TIMEZONE", "Australia/Melbourne")))


def _excluded_ids() -> set[str]:
    raw = str(_setting("STARTUP_GRANTS_EXCLUDED_COMPANY_IDS", "") or "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _openai_client():
    from openai import OpenAI

    api_key = _setting("OPENAI_API_KEY", "")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    return OpenAI(api_key=api_key, timeout=30, max_retries=1)


# --- Startups -----------------------------------------------------------------


def eligible_startups() -> list[dict]:
    """Open, real startups with a description: the pool for picks and matches.

    Only the fields a founder entered to describe their startup are used.
    Pulse updates, metrics and documents are never sent or posted.
    """
    from founder_tools.models import StartupMembership, VibeRaisingCompany
    from founder_tools.profile_fields import profile_details, visible_companies
    from startup_updates.models import StartupProfile

    excluded = _excluded_ids()
    companies = visible_companies(
        VibeRaisingCompany.objects.filter(closed_at__isnull=True, organization__isnull=False)
        .select_related("organization", "profile__user")
    ).order_by("created_at", "pk")
    profiles = {
        p.organization_id: p for p in StartupProfile.objects.filter(organization_id__in=[c.organization_id for c in companies])
    }
    memberships = {}
    for row in StartupMembership.objects.filter(
        company__in=companies, removed_at__isnull=True, user__is_active=True,
    ).select_related("user").order_by("joined_at"):
        memberships.setdefault(row.company_id, []).append(row.user)

    rows, seen_orgs = [], set()
    for company in companies:
        if str(company.pk).lower() in excluded or company.organization_id in seen_orgs:
            continue
        profile = profiles.get(company.organization_id)
        description = (getattr(profile, "short_description", "") or "").strip()
        problem = (getattr(profile, "problem_solved", "") or "").strip()
        if not (description or problem):
            continue
        seen_orgs.add(company.organization_id)
        users = list(memberships.get(company.pk, []))
        if company.membership_policy == VibeRaisingCompany.LEGACY_ACCESS and company.profile_id:
            owner = company.profile.user
            if owner and owner.is_active and owner not in users:
                users.insert(0, owner)
        mentions = []
        for user in users:
            slack_id = (user.slack_id or "").strip()
            if slack_id and slack_id not in mentions:
                mentions.append(slack_id)
        rows.append({
            "company_id": str(company.pk),
            "name": company.name,
            "domain": company.domain or company.organization.domain or "",
            "location": company.location or "",
            "stage": getattr(profile, "stage", "") or "",
            "kind": getattr(profile, "organization_kind", "") or "",
            "description": description,
            "problem": problem,
            "audience": (getattr(profile, "target_audience", "") or "").strip(),
            "has_revenue": profile_details(company.organization).get("hasRevenue", ""),
            "abn_verified": bool(company.abr_verified_at),
            "mentions": mentions,
            "created_at": company.created_at.isoformat() if company.created_at else "",
        })
    return rows


def _last_researched() -> dict[str, str]:
    last = {}
    for run_date, picked in GrantScanRun.objects.order_by("run_date").values_list("run_date", "picked"):
        for row in picked or []:
            if isinstance(row, dict) and row.get("company_id"):
                last[str(row["company_id"])] = run_date.isoformat()
    return last


def _recently_posted_keys(today: date) -> set[str]:
    since = today - timedelta(days=int(_setting("STARTUP_GRANTS_REPOST_AFTER_DAYS", 90)))
    keys = set()
    for matches in GrantScanRun.objects.filter(
        status=GrantScanRun.POSTED, run_date__gte=since,
    ).values_list("matches", flat=True):
        for item in matches or []:
            if isinstance(item, dict) and item.get("key"):
                keys.add(item["key"])
    return keys


# --- OpenAI background responses ----------------------------------------------


def _submit(prompt: str, *, model: str, effort: str, schema: dict, name: str, web_search: bool, client=None) -> str:
    client = client or _openai_client()
    kwargs = {
        "model": model,
        "input": prompt,
        "background": True,
        "store": True,
        "reasoning": {"effort": effort},
        "text": {"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
    }
    if web_search:
        kwargs["tools"] = [{"type": "web_search", "user_location": {"type": "approximate", "country": "AU"}}]
    response = client.responses.create(**kwargs)
    return response.id


def _poll(response_id: str, client=None) -> tuple[str, str]:
    """(status, output_text). Status is OpenAI's: queued, in_progress, completed, failed, ..."""
    response = (client or _openai_client()).responses.retrieve(response_id)
    status = getattr(response, "status", "") or ""
    return status, (getattr(response, "output_text", "") or "") if status == "completed" else ""


def _url_alive(url: str) -> bool:
    """Drop pages that are gone. Sites that block bots (403/405/429) are kept."""
    try:
        response = requests.get(url, timeout=URL_CHECK_TIMEOUT_SECONDS, allow_redirects=True, stream=True,
                                headers={"User-Agent": "Mozilla/5.0 (compatible; MLAI-Roo/1.0)"})
        response.close()
    except requests.RequestException:
        return False
    return response.status_code not in DEAD_URL_STATUSES and response.status_code < 500


# --- Run steps ----------------------------------------------------------------


def start_run(*, today: date, trigger_source: str = "daily_scheduler", company_ids: list[str] | None = None,
              post_to_slack: bool | None = None, client=None) -> GrantScanRun:
    """Pick startups and submit one research request per pick."""
    pool = eligible_startups()
    if company_ids:
        wanted = {str(value).lower() for value in company_ids}
        picks = [row for row in pool if row["company_id"].lower() in wanted]
    else:
        picks = logic.choose_picks(pool, _last_researched(), int(_setting("STARTUP_GRANTS_PICKS_PER_DAY", 2)))
    if post_to_slack is None:
        post_to_slack = bool(_setting("STARTUP_GRANTS_SLACK_POST_ENABLED", False))
    run = GrantScanRun(run_date=today, trigger_source=trigger_source, post_to_slack=post_to_slack)
    if not picks:
        run.status, run.error_message, run.completed_at = GrantScanRun.NO_MATCHES, "no eligible startups", timezone.now()
        run.save()
        return run
    picked = []
    for startup in picks:
        response_id = _submit(
            logic.research_prompt(startup, today),
            model=_setting("STARTUP_GRANTS_RESEARCH_MODEL", "gpt-6.2-astra"),
            effort=_setting("STARTUP_GRANTS_RESEARCH_EFFORT", "high"),
            schema=logic.RESEARCH_SCHEMA, name="grant_research", web_search=True, client=client,
        )
        picked.append({"company_id": startup["company_id"], "name": startup["name"], "response_id": response_id})
    run.picked = picked
    run.save()
    logger.info("startup_grants run=%s started picks=%s", run.pk, [p["company_id"] for p in picked])
    return run


def _finish(run: GrantScanRun, status: str, *, error: str = "", fields=()):
    run.status, run.error_message, run.completed_at = status, error[:2000], timezone.now()
    run.save(update_fields=["status", "error_message", "completed_at", "updated_at", *fields])
    logger.log(logging.ERROR if status == GrantScanRun.FAILED else logging.INFO,
               "startup_grants run=%s status=%s %s", run.pk, status, error[:300])


def _timed_out(run: GrantScanRun) -> bool:
    limit = timedelta(minutes=int(_setting("STARTUP_GRANTS_RUN_TIMEOUT_MINUTES", 90)))
    return timezone.now() - run.created_at > limit


def advance_run(run: GrantScanRun, *, client=None, url_check=None, post=None) -> GrantScanRun:
    """Move an open run forward by at most one step."""
    if run.status == GrantScanRun.RESEARCHING:
        return _advance_research(run, client=client, url_check=url_check or _url_alive, post=post)
    if run.status == GrantScanRun.MATCHING:
        return _advance_matching(run, client=client, post=post)
    return run


def _advance_research(run, *, client, url_check, post):
    outputs = []
    for row in run.picked:
        status, text = _poll(row["response_id"], client=client)
        if status in ("queued", "in_progress"):
            if _timed_out(run):
                _finish(run, GrantScanRun.FAILED, error="research timed out")
            return run
        if status != "completed":
            logger.warning("startup_grants run=%s research for %s ended %s", run.pk, row["company_id"], status)
            continue
        outputs.append((row, logic.parse_json_output(text)))
    if not outputs:
        _finish(run, GrantScanRun.FAILED, error="every research request failed")
        return run

    today = run.run_date
    posted, seen, pool = _recently_posted_keys(today), set(), {}
    for row, output in outputs:
        for item in logic.clean_opportunities(
            (output or {}).get("opportunities"), today=today,
            min_fit=float(_setting("STARTUP_GRANTS_MIN_FIT", 0.8)), posted_keys=posted, seen_keys=seen,
        ):
            pool.setdefault(row["company_id"], []).append(item)
    # Best opportunities across picks, at least one per pick where it has one.
    limit = int(_setting("STARTUP_GRANTS_MAX_OPPORTUNITIES", 3))
    chosen, names = [], {row["company_id"]: row["name"] for row in run.picked}
    queues = [list(items) for items in pool.values()]
    while len(chosen) < limit and any(queues):
        for queue in queues:
            while queue and len(chosen) < limit:
                item = queue.pop(0)
                if url_check(item["url"]):
                    chosen.append(item)
                    break
    for item in chosen:
        owner = next(cid for cid, items in pool.items() if item in items)
        item["startups"] = [{"company_id": owner, "name": names[owner], "mentions": [], "reason": item["why_fit"]}]
    run.opportunities = chosen
    if not chosen:
        run.save(update_fields=["opportunities", "updated_at"])
        _finish(run, GrantScanRun.NO_MATCHES)
        return run

    picked_ids = {row["company_id"] for row in run.picked}
    candidates = [s for s in eligible_startups() if s["company_id"] not in picked_ids][:MAX_MATCH_CANDIDATES]
    if not candidates:
        run.save(update_fields=["opportunities", "updated_at"])
        return _publish(run, [], post=post)
    run.match_response_id = _submit(
        logic.match_prompt(chosen, candidates, today),
        model=_setting("STARTUP_GRANTS_MATCH_MODEL", "gpt-6.2-astra"), effort="medium",
        schema=logic.MATCH_SCHEMA, name="grant_matches", web_search=False, client=client,
    )
    run.status = GrantScanRun.MATCHING
    run.save(update_fields=["opportunities", "match_response_id", "status", "updated_at"])
    return run


def _advance_matching(run, *, client, post):
    status, text = _poll(run.match_response_id, client=client)
    if status in ("queued", "in_progress"):
        if _timed_out(run):
            # The picks' own matches are still worth posting.
            return _publish(run, None, post=post)
        return run
    return _publish(run, logic.parse_json_output(text) if status == "completed" else None, post=post)


def _publish(run, match_output, *, post):
    pool = {s["company_id"]: s for s in eligible_startups()}
    items = logic.apply_matches(
        run.opportunities, match_output, {k: v for k, v in pool.items() if k not in {p["company_id"] for p in run.picked}},
        min_fit=float(_setting("STARTUP_GRANTS_MIN_FIT", 0.8)), max_extra=int(_setting("STARTUP_GRANTS_MAX_EXTRA_STARTUPS", 4)),
    )
    # Mentions come from today's records, never from the model.
    for item in items:
        for startup in item["startups"]:
            startup["mentions"] = (pool.get(startup["company_id"]) or {}).get("mentions", [])
    message = logic.format_message(run.run_date, items)
    run.matches, run.message_text = items, message["text"]
    run.slack_channel = str(_setting("STARTUP_GRANTS_SLACK_CHANNEL", "C0BER6QSLDN"))
    fields = ["matches", "message_text", "slack_channel"]
    if not run.post_to_slack:
        _finish(run, GrantScanRun.READY, fields=fields)
        return run
    # Claim the send so a manual run and the scheduler can never both post.
    claimed = GrantScanRun.objects.filter(pk=run.pk, status__in=GrantScanRun.OPEN_STATUSES).update(
        status=GrantScanRun.POSTING, updated_at=timezone.now(),
    )
    if not claimed:
        run.refresh_from_db()
        return run
    run.status = GrantScanRun.POSTING
    send = post or _post_to_slack
    try:
        ok, ts = send(run.slack_channel, message)
    except Exception as exc:  # Slack client errors must not leave the claim open
        ok, ts = False, None
        logger.exception("startup_grants run=%s Slack post raised: %s", run.pk, exc)
    if not ok:
        _finish(run, GrantScanRun.FAILED, error="Slack post failed", fields=fields)
        return run
    run.slack_ts = ts or ""
    _finish(run, GrantScanRun.POSTED, fields=[*fields, "slack_ts"])
    if _setting("STARTUP_GRANTS_DM_NON_MEMBERS_ENABLED", False):
        try:
            run.dm_sent = _dm_founders_outside_channel(run, items)
            run.save(update_fields=["dm_sent", "updated_at"])
        except Exception:
            logger.exception("startup_grants run=%s founder DMs failed", run.pk)
    return run


def _dm_founders_outside_channel(run, items, *, slack=None) -> list[str]:
    """A bot's mention does not notify people outside the channel, so DM them once."""
    if slack is None:
        from integrations.services.slack import SlackService as slack
    client = slack.get_client()
    members, cursor = set(), None
    while True:
        page = client.conversations_members(channel=run.slack_channel, limit=1000, cursor=cursor)
        members.update(page.get("members") or [])
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    permalink = ""
    if run.slack_ts:
        permalink = client.chat_getPermalink(channel=run.slack_channel, message_ts=run.slack_ts).get("permalink") or ""
    per_person: dict[str, tuple[str, list[dict]]] = {}
    for item in items:
        for startup in item.get("startups") or []:
            for slack_id in (startup.get("mentions") or [])[: logic.MAX_MENTIONS_PER_STARTUP]:
                if slack_id in members:
                    continue
                name, found = per_person.setdefault(slack_id, (startup["name"], []))
                if item not in found:
                    found.append(item)
    sent = []
    for slack_id, (name, found) in per_person.items():
        ok, _ts = slack.send_dm(slack_id, logic.dm_text(name, found, permalink))
        if ok:
            sent.append(slack_id)
    return sent


def _post_to_slack(channel_id: str, message: dict) -> tuple[bool, str | None]:
    from integrations.services.slack import SlackService

    return SlackService.send_message(channel_id, message["text"], blocks=message["blocks"])


# --- Scheduler entry point ----------------------------------------------------


def run_startup_grants_scheduler(now: datetime | None = None) -> dict:
    """One short step per tick; safe to call every scheduler loop."""
    if not _setting("STARTUP_GRANTS_ENABLED", False):
        return {"status": "skipped", "reason": "disabled"}
    open_run = GrantScanRun.objects.filter(status__in=GrantScanRun.OPEN_STATUSES).order_by("created_at").first()
    if open_run:
        run = advance_run(open_run)
        return {"status": "ok", "run_id": run.pk, "run_status": run.status}
    local_now = _local_now(now)
    today = local_now.date()
    window = (int(_setting("STARTUP_GRANTS_SCHEDULE_HOUR", 10)), int(_setting("STARTUP_GRANTS_SCHEDULE_MINUTE", 0)))
    if (local_now.hour, local_now.minute) < window:
        return {"status": "skipped", "reason": "before_schedule_window"}
    with transaction.atomic():
        if GrantScanRun.objects.select_for_update().filter(run_date=today, trigger_source="daily_scheduler").exists():
            return {"status": "skipped", "reason": "run_already_exists"}
        run = start_run(today=today)
    return {"status": "ok", "run_id": run.pk, "run_status": run.status}
