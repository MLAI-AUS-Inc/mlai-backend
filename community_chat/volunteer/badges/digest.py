"""The daily badge report: ``build_digest`` (data) and ``render_blocks`` (Slack Block Kit).

``build_digest`` turns the day's in-progress tallies (kept in
``BadgeDigestRun.payload`` by the daily job) and the badge rows written since
the previous report into the final, bounded payload, and marks the run
complete. The payload holds ids, badge ids, display names and account tokens
only: never emails, never evidence text. Each section keeps a total plus at
most ``SECTION_CAP`` rows.

Which grants a report lists: grant and tier rows whose ``occurred_at`` (the
write time) falls between the previous report's build time and this build, of
every source except ``backfill``. Backfill rows appear only as one Catch-up
line per reviewed batch.

``render_blocks`` is pure (no queries), so it is tested database-free: at most
50 blocks, at most 3,000 characters per text block, no ``@`` anywhere.
"""

from datetime import date, timedelta
from urllib.parse import quote, urlencode

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from ..access import community_id
from ..models import BadgeDigestRun, BadgeRuleState, VolunteerSourceReceipt
from . import keys
from .catalogue import definition
from .rules import REGISTRY
from .state import start_of_local_day

SECTION_CAP = 200
SILENT_DAYS = 14
MAX_BLOCKS = 50
MAX_TEXT = 3000
NAMES_PER_BADGE = 8
BADGE_GROUPS = 10
WAITING_CARDS = 5
REVOKED_ROWS = 10
MEMBER_FALLBACK = "MLAI member"
PAYLOAD_VERSION = 1

REVOKE_LABELS = {
    "refunded": "refunded", "reversed": "approval reversed", "attendance_removed": "check-in removed",
    "account_merge": "accounts merged", "backfill_batch_withdrawn": "catch-up batch withdrawn",
}
SOURCE_LINES = {
    "owner": "You get this because you own the MLAI badge report.",
    "portfolio": "You get this as part of the community portfolio. Change it in Admin → Users and teams.",
    "opt_in": "You get this because you opted in. Change it in Admin → Users and teams.",
}


def _badge_rows(kind, status, window, *, time_field="occurred_at", sources=None):
    """Total per badge and the first ``SECTION_CAP`` rows for one kind of badge row in the window."""
    query = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind=kind, status=status,
        **{f"{time_field}__gte": window[0], f"{time_field}__lt": window[1]},
    )
    if sources == "named":
        # Every source except the backfill; rows from the reviewed import have no source key.
        query = query.filter(Q(metadata__source__in=["auto", "approval"]) | ~Q(metadata__has_key="source"))
    totals = dict(query.values_list("metadata__badge_id").annotate(n=Count("pk")).values_list(
        "metadata__badge_id", "n",
    ))
    rows = list(query.order_by(time_field, "pk").values(
        "actor_id", "metadata__badge_id", "metadata__threshold", "metadata__revoked_reason",
    )[:SECTION_CAP])
    return totals, rows


def _group(totals, rows, *, tiered=False):
    groups = {}
    for row in rows:
        badge_id = row["metadata__badge_id"]
        if not isinstance(badge_id, str):
            continue
        group = groups.setdefault(badge_id, dict(badge_id=badge_id, total=int(totals.get(badge_id, 0)), members=[]))
        member = dict(user_id=row["actor_id"])
        if tiered:
            member["tier"] = row["metadata__threshold"]
        group["members"].append(member)
    for badge_id, total in totals.items():
        if isinstance(badge_id, str) and badge_id not in groups:
            groups[badge_id] = dict(badge_id=badge_id, total=int(total), members=[])
    ordered = sorted(groups.values(), key=lambda group: (-group["total"], group["badge_id"]))
    return dict(total=sum(group["total"] for group in ordered), groups=ordered[:SECTION_CAP])


def _shadow_section(shadow):
    groups = []
    for badge_id, section in sorted((shadow or {}).items()):
        members = [dict(user_id=row[0], tier=row[1]) for row in section.get("rows", [])][:SECTION_CAP]
        groups.append(dict(badge_id=badge_id, total=int(section.get("total", len(members))), members=members))
    groups.sort(key=lambda group: (-group["total"], group["badge_id"]))
    return dict(total=sum(group["total"] for group in groups), groups=groups[:SECTION_CAP])


def _waiting():
    query = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND, status=keys.PROPOSED,
    )
    rows = list(query.order_by("occurred_at", "pk").values(
        "pk", "actor_id", "metadata__badge_id", "metadata__nominated_by",
    )[:SECTION_CAP])
    return dict(total=query.count(), rows=[
        dict(proposal_id=str(row["pk"]), user_id=row["actor_id"], badge_id=row["metadata__badge_id"],
             nominated_by="Committee" if row["metadata__nominated_by"] is not None else "Badge rule")
        for row in rows
    ])


def _catch_up(window):
    rows = (VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind=keys.GRANT_KIND, status=keys.AWARDED,
        occurred_at__gte=window[0], occurred_at__lt=window[1], metadata__source="backfill",
    ).values_list("metadata__evidence_sha256").annotate(
        badges=Count("pk"), members=Count("actor_id", distinct=True),
    ).values_list("metadata__evidence_sha256", "badges", "members"))
    return [dict(plan=str(sha or "")[:12], badges=badges, members=members)
            for sha, badges, members in sorted(rows, key=lambda row: str(row[0] or ""))][:SECTION_CAP]


def _rule_health(now, mode):
    states = {row["rule_id"]: row for row in BadgeRuleState.objects.filter(
        community=community_id(), rule_id__in=sorted(REGISTRY),
    ).values("rule_id", "initialised_at", "last_hit_at", "live_from")}
    quiet_before = now - timedelta(days=SILENT_DAYS)
    silent, shadow = [], []
    for rule_id, rule in sorted(REGISTRY.items()):
        if getattr(rule, "backfill_only", False):
            continue
        state = states.get(rule_id)
        if state is None:
            continue
        last = state["last_hit_at"]
        if state["initialised_at"] <= quiet_before and (last is None or last < quiet_before):
            silent.append(rule_id)
        if state["live_from"] is None:
            shadow.append(rule_id)
    return silent, (shadow if mode == "live" else [])


def _deliveries(local_date):
    from roo.models import StaffDigestDelivery

    return dict(StaffDigestDelivery.objects.filter(
        notification="badge_digest", local_date=local_date - timedelta(days=1),
    ).values_list("state").annotate(n=Count("pk")).values_list("state", "n"))


def _people(user_ids):
    from django.contrib.auth import get_user_model

    ids = sorted({uid for uid in user_ids if isinstance(uid, int)})
    if not ids:
        return {}
    return {
        row["pk"]: dict(name=f"{row['first_name']} {row['last_name']}".strip() or MEMBER_FALLBACK,
                        profile_id=str(row["community_chat_profile_id"]))
        for row in get_user_model().objects.filter(pk__in=ids).values(
            "pk", "first_name", "last_name", "community_chat_profile_id",
        )
    }


def _window(local_date, now):
    previous = (BadgeDigestRun.objects.filter(community=community_id(), complete=True, local_date__lt=local_date)
                .order_by("-local_date").values_list("payload__built_at", flat=True).first())
    start = None
    if isinstance(previous, str):
        from django.utils.dateparse import parse_datetime

        start = parse_datetime(previous)
    if start is None:
        start = start_of_local_day(now) - timedelta(days=1)
    return start, now


def build_digest(local_date, *, now=None, built_late=()):
    """Build and store the final report for ``local_date``; mark the run complete. Returns the run.

    Bounded: a fixed number of queries, and at most ``SECTION_CAP`` rows per section.
    """
    now = now or timezone.now()
    run, _ = BadgeDigestRun.objects.get_or_create(
        community=community_id(), local_date=local_date,
        defaults=dict(mode="shadow", payload={}, complete=False),
    )
    progress = dict(run.payload or {})
    mode = "live" if progress.get("live_rules") else "shadow"
    window = _window(local_date, now)
    new = _group(*_badge_rows(keys.GRANT_KIND, keys.AWARDED, window, sources="named"))
    tiers = _group(*_badge_rows(keys.TIER_KIND, keys.AWARDED, window, sources="named"), tiered=True)
    revoked_totals, revoked_rows = _badge_rows(keys.GRANT_KIND, keys.REVOKED, window, time_field="updated_at")
    revoked = dict(total=sum(revoked_totals.values()), rows=[
        dict(user_id=row["actor_id"], badge_id=row["metadata__badge_id"],
             reason=str(row["metadata__revoked_reason"] or "")) for row in revoked_rows
    ])
    shadow = _shadow_section(progress.get("shadow"))
    waiting = _waiting()
    silent, still_shadow = _rule_health(now, mode)
    user_ids = [m["user_id"] for section in (new, tiers, shadow) for g in section["groups"] for m in g["members"]]
    user_ids += [row["user_id"] for row in (*waiting["rows"], *revoked["rows"])]
    payload = dict(
        version=PAYLOAD_VERSION, complete=True, local_date=local_date.isoformat(), mode=mode,
        built_at=now.isoformat(), window=dict(start=window[0].isoformat(), end=window[1].isoformat()),
        built_late=sorted(built_late),
        scan_pending=sorted(built_late),
        shadow_completed=dict(progress.get("shadow_completed") or {}),
        shadow_waiting=list(progress.get("shadow_waiting") or []),
        sections=dict(new_badges=new, tier_ups=tiers, waiting=waiting, revoked=revoked,
                      would_have_awarded=shadow, catch_up=_catch_up(window),
                      state_counts=dict(progress.get("state_counts") or {})),
        needs_attention=dict(
            silent_rules=silent, rule_errors=dict(progress.get("rule_errors") or {}),
            row_errors=dict(progress.get("row_errors") or {}), ineligible=dict(progress.get("ineligible") or {}),
            rules_in_shadow=still_shadow, deliveries=_deliveries(local_date),
        ),
        counts=dict(progress.get("counts") or {}),
        people={str(uid): person for uid, person in _people(user_ids).items()},
    )
    BadgeDigestRun.objects.filter(pk=run.pk).update(payload=payload, mode=mode, complete=True, updated_at=now)
    run.payload, run.mode, run.complete = payload, mode, True
    return run


# Rendering (pure).

def _frontend(path, **query):
    base = str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "").rstrip("/")
    url = f"{base}/#/{path.lstrip('/')}"
    return f"{url}?{urlencode(query)}" if query else url


def _escape(text):
    """Slack mrkdwn escaping; ``@`` is dropped so a name can never mention anyone."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "")


def _badge_label(badge_id):
    entry = definition(badge_id) or {}
    name = _escape(entry.get("name") or badge_id)
    return f"{name} :lock:" if entry.get("private") else name


def _person(people, user_id):
    person = people.get(str(user_id)) or {}
    name = _escape(person.get("name") or MEMBER_FALLBACK)
    profile = person.get("profile_id")
    if not profile:
        return name
    return f"<{_frontend('admin/member-progress', member=profile)}|{name}>"


def _clip(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…"


def _section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": _clip(text)}}


def _context(text):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": _clip(text)}]}


def _group_lines(section, people, local_date, *, tiered=False):
    lines = []
    for group in section["groups"][:BADGE_GROUPS]:
        names = []
        for member in group["members"][:NAMES_PER_BADGE]:
            name = _person(people, member["user_id"])
            if tiered and member.get("tier") is not None:
                name = f"{name} ({member['tier']})"
            names.append(name)
        rest = group["total"] - len(names)
        text = f"*{_badge_label(group['badge_id'])}* ×{group['total']} — {', '.join(names) or 'members'}"
        if rest > 0:
            link = _frontend("admin/badges/recent", date=local_date, badge=group["badge_id"])
            text += f" <{link}|and {rest} more>"
        lines.append(_section(text))
    extra = len(section["groups"]) - BADGE_GROUPS
    if extra > 0:
        lines.append(_context(f"and {extra} more badges"))
    return lines


def _attention_line(payload):
    attention = payload.get("needs_attention") or {}
    parts = []
    if attention.get("silent_rules"):
        parts.append(f"{len(attention['silent_rules'])} rules quiet {SILENT_DAYS} days")
    if attention.get("rule_errors"):
        errors = ", ".join(f"{rule} {name}" for rule, name in sorted(attention["rule_errors"].items()))
        parts.append(f"{len(attention['rule_errors'])} rule errors ({errors})")
    if attention.get("row_errors"):
        parts.append(f"{sum(attention['row_errors'].values())} row errors")
    ineligible = attention.get("ineligible") or {}
    if ineligible:
        detail = ", ".join(f"{reason} {count}" for reason, count in sorted(ineligible.items()))
        parts.append(f"{sum(ineligible.values())} not eligible ({detail})")
    if attention.get("no_slack_identity"):
        parts.append(f"{attention['no_slack_identity']} recipients skipped for no Slack identity")
    if payload.get("built_late"):
        parts.append(f"Built late: {len(payload['built_late'])} rules still catching up")
    if attention.get("rules_in_shadow"):
        parts.append(f"{len(attention['rules_in_shadow'])} rules still in shadow")
    deliveries = attention.get("deliveries") or {}
    if deliveries:
        detail = ", ".join(f"{state} {count}" for state, count in sorted(deliveries.items()))
        parts.append(f"yesterday's report: {detail}")
    return "Needs attention: " + " · ".join(_escape(part) for part in parts) if parts else ""


def _decision_buttons(sign, proposal_id):
    """Signed Approve and Skip buttons for one proposal, or none when it cannot be signed."""
    from .actions import APPROVE_ACTION, SKIP_ACTION, BadgeActionTokenError

    try:
        approve, skip = sign(proposal_id, "approve"), sign(proposal_id, "skip")
    except (BadgeActionTokenError, TypeError, ValueError):
        return []
    return [
        {"type": "button", "action_id": APPROVE_ACTION, "style": "primary",
         "text": {"type": "plain_text", "text": "Approve"}, "value": approve},
        {"type": "button", "action_id": SKIP_ACTION,
         "text": {"type": "plain_text", "text": "Skip"}, "value": skip},
    ]


def render_blocks(run, recipient=None, sign=None):
    """``(text, blocks)`` for one recipient. ``recipient`` may carry ``source`` (owner, portfolio, opt_in).

    ``sign(proposal_id, decision) -> token``, when given (B13, signed buttons
    switched on), adds Approve and Skip buttons beside each Review link; without
    it the report keeps Review links only.

    Pure: reads only ``run.payload`` (and calls ``sign``). At most ``MAX_BLOCKS`` blocks; names
    never carry ``@``; links go to the admin app only.
    """
    payload = run.payload if isinstance(getattr(run, "payload", None), dict) else {}
    sections = payload.get("sections") or {}
    people = payload.get("people") or {}
    local_date = str(payload.get("local_date") or getattr(run, "local_date", ""))
    shadow = payload.get("mode", "shadow") != "live"
    try:
        day = date.fromisoformat(local_date)
        heading = f"{day:%a} {day.day} {day:%b}"
    except ValueError:
        heading = local_date
    empty_groups = {"total": 0, "groups": []}
    new = sections.get("new_badges") or empty_groups
    would = sections.get("would_have_awarded") or empty_groups
    tiers = sections.get("tier_ups") or empty_groups
    waiting = sections.get("waiting") or {"total": 0, "rows": []}
    revoked = sections.get("revoked") or {"total": 0, "rows": []}
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"Badge report · {heading}"}}]
    if shadow:
        blocks.append(_context("Would have awarded — nothing reached members yet"))
    summary = (f"*{new['total']}* new badges · *{tiers['total']}* tier-ups · "
               f"*{waiting['total']}* waiting for approval · *{revoked['total']}* revoked")
    if shadow:
        summary = f"*{would['total']}* would have awarded · " + summary
    empty = not (new["total"] or would["total"] or tiers["total"] or waiting["total"] or revoked["total"])
    body = []
    if empty:
        body.append(_section("No new badges yesterday."))
    else:
        body.append(_section(summary))
        body.append({"type": "divider"})
    if shadow and would["total"]:
        body.append(_section("*Would have awarded*"))
        body += _group_lines(would, people, local_date)
    if new["total"]:
        body.append(_section("*New badges*"))
        body += _group_lines(new, people, local_date)
    if tiers["total"]:
        body.append(_section("*Tier-ups*"))
        body += _group_lines(tiers, people, local_date, tiered=True)
    if waiting["total"]:
        body.append(_section("*Waiting for approval*"))
        for row in waiting["rows"][:WAITING_CARDS]:
            link = _frontend(f"admin/badges/proposals/{quote(str(row['proposal_id']))}")
            body.append(_section(f"{_person(people, row['user_id'])} · *{_badge_label(row['badge_id'])}* · "
                                 f"nominated by {_escape(row['nominated_by'])}"))
            elements = [{"type": "button", "text": {"type": "plain_text", "text": "Review"}, "url": link}]
            if sign is not None:
                elements += _decision_buttons(sign, row["proposal_id"])
            body.append({"type": "actions", "elements": elements})
        rest = waiting["total"] - min(len(waiting["rows"]), WAITING_CARDS)
        if rest > 0:
            body.append(_context(f"<{_frontend('admin/badges/proposals')}|and {rest} more>"))
    if revoked["total"]:
        lines = [f"{_person(people, row['user_id'])} · {_badge_label(row['badge_id'])} · "
                 f"{_escape(REVOKE_LABELS.get(row['reason'], row['reason'] or 'revoked'))}"
                 for row in revoked["rows"][:REVOKED_ROWS]]
        body.append(_section("*Revoked*\n" + "\n".join(lines)))
    if not shadow and would["total"]:
        body.append(_section("*Still in shadow* (would have awarded)"))
        body += _group_lines(would, people, local_date)
    for batch in sections.get("catch_up") or ():
        body.append(_context(f"Catch-up: {batch['badges']} badges to {batch['members']} members, "
                             f"plan {_escape(batch['plan'])}"))
    counts = sections.get("state_counts") or {}
    for rule_id, count in sorted(counts.items()):
        body.append(_context(f"{_escape(rule_id)}: {count} members would qualify"))
    footer = []
    attention = _attention_line(payload)
    if attention:
        footer.append(_context(attention))
    source = (recipient or {}).get("source") if isinstance(recipient, dict) else getattr(recipient, "source", None)
    if source in SOURCE_LINES:
        footer.append(_context(SOURCE_LINES[source]))
    room = MAX_BLOCKS - len(blocks) - len(footer)
    if len(body) > room:
        body = body[:room - 1] + [_context("More in the admin app.")]
    blocks += body + footer
    text = f"Badge report {heading}: " + ("No new badges yesterday." if empty else summary.replace("*", ""))
    return _escape(text), blocks
