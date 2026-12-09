"""Pure rules for the daily grants scan: prompts, parsing, filtering and the post.

Nothing here touches Django, OpenAI or Slack, so the rules are unit tested
without a database (tests/test_startup_grants_unit.py).
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Opportunities closing sooner than this are not worth a founder's attention.
MIN_DAYS_TO_DEADLINE = 7
MAX_MENTIONS_PER_STARTUP = 2
OPPORTUNITY_KINDS = ("grant", "free_credits", "program", "competition", "tax_incentive", "other")

RESEARCH_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["opportunities"],
    "properties": {
        "opportunities": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "title", "provider", "url", "kind", "amount", "deadline", "rolling",
                    "open_now", "summary", "eligibility", "why_fit", "fit",
                ],
                "properties": {
                    "title": {"type": "string"},
                    "provider": {"type": "string"},
                    "url": {"type": "string", "description": "Official page for this opportunity."},
                    "kind": {"type": "string", "enum": list(OPPORTUNITY_KINDS)},
                    "amount": {"type": "string", "description": "e.g. 'Up to $50k', '$5k AWS credits', '' if not stated."},
                    "deadline": {"type": "string", "description": "YYYY-MM-DD, or '' when rolling."},
                    "rolling": {"type": "boolean"},
                    "open_now": {"type": "boolean"},
                    "summary": {"type": "string", "description": "What it is, max 15 words."},
                    "eligibility": {"type": "string", "description": "Key eligibility rules, max 30 words."},
                    "why_fit": {"type": "string", "description": "Why it fits this startup, max 15 words."},
                    "fit": {"type": "number", "description": "0-1. 0.8+ only when every eligibility rule is clearly met."},
                },
            },
        },
    },
}

MATCH_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["matches"],
    "properties": {
        "matches": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["opportunity_index", "company_id", "fit", "reason"],
                "properties": {
                    "opportunity_index": {"type": "integer"},
                    "company_id": {"type": "string"},
                    "fit": {"type": "number"},
                    "reason": {"type": "string", "description": "Max 12 words, from the description only."},
                },
            },
        },
    },
}


_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)?")
_URL = re.compile(r"\(?<?https?://\S+")


def _plain(value) -> str:
    """Drop web-search citations, markdown links and bare URLs the model adds to prose."""
    text = str(value or "")
    text = re.sub(r"\s*\(\[[^\]]*\]\([^)]*\)\)", "", text)  # ([site](url)) citation
    text = re.sub(r"\s*\(\[[^\]]*\]\(.*$", "", text)  # citation cut off at the end
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub("", text)
    text = re.sub(r"\s+([.,;:])", r"\1", text)
    return " ".join(text.split()).strip(" (")


def _clip(value, limit):
    text = _plain(value)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def startup_brief(startup: dict, *, limit: int = 600) -> str:
    """A short public description of a startup; never private updates or numbers."""
    parts = [f"Name: {startup.get('name') or 'Unknown'}"]
    for label, key in (
        ("Website", "domain"), ("Location", "location"), ("Stage", "stage"), ("Type", "kind"),
        ("What they do", "description"), ("Problem", "problem"), ("Customers", "audience"),
        ("Has revenue", "has_revenue"),
    ):
        value = startup.get(key)
        if value:
            parts.append(f"{label}: {_clip(value, 300)}")
    if startup.get("abn_verified"):
        parts.append("Registered Australian entity (ABN verified)")
    return _clip("; ".join(parts), limit)


def research_prompt(startup: dict, today: date) -> str:
    return f"""You are Roo, MLAI's startup support assistant in Australia. Today is {today.isoformat()}.

Find grants and free opportunities this startup could apply for right now:
government grants (federal, state, local), accelerator or incubator programs
with free support, free cloud/AI/software credits, competitions with prizes,
and R&D or tax incentives.

Startup:
{startup_brief(startup, limit=1500)}

Search widely: business.gov.au grant finder, state government grant portals
(e.g. Breakthrough Victoria, LaunchVic, Jobs and Skills NSW / Investment NSW,
Advance Queensland, SA, WA, Tasmania, ACT and NT programs), CSIRO, ARC,
Austrade, council grants, university programs, corporate startup programs,
and cloud/AI provider startup credits. Read the startup's website if helpful.

Rules, all must hold for every opportunity you return:
- It is open to apply now (open_now true), or rolling, and does not close
  within {MIN_DAYS_TO_DEADLINE} days.
- The startup clearly meets the stated eligibility (location, entity type,
  stage, sector, revenue). If you are not sure, leave it out.
- It is genuinely aligned with what this startup does, not a generic perk any
  company could take. Fit 0.8+ only for a strong, specific match.
- url is the official page (government or provider), never a listicle or
  aggregator blog.
- Plain Australian English. No hype. No links, sources or citations inside
  summary, eligibility or why_fit: the url field carries the link.

Return at most 5 opportunities, best first. Return an empty list if nothing
is a strong match. Quality over quantity: an empty list is a good answer."""


def match_prompt(opportunities: list[dict], candidates: list[dict], today: date) -> str:
    lines = []
    for index, item in enumerate(opportunities):
        lines.append(
            f"[{index}] {item['title']} ({item['provider']}). {item.get('summary', '')} "
            f"Eligibility: {item.get('eligibility', '')}"
        )
    startups = [f"- id={c['company_id']}: {startup_brief(c, limit=420)}" for c in candidates]
    return f"""You are Roo, MLAI's startup support assistant in Australia. Today is {today.isoformat()}.

These opportunities were found for other startups:
{chr(10).join(lines)}

Which of these startups would each opportunity ALSO be a strong fit for?
{chr(10).join(startups)}

Rules:
- Only include a startup when it clearly meets the eligibility and the
  opportunity is genuinely aligned with what it does. When unsure, leave it out.
- fit is 0-1; 0.8+ only for a strong, specific match.
- reason: max 12 words saying why this opportunity suits them, based only on
  the description above. Never mention revenue, funding or anything not in
  the description.
- Use the exact id given. Return an empty list if nothing fits."""


def parse_json_output(text: str) -> dict | None:
    """Read the model's JSON, tolerating a code fence or prose around it."""
    if not text:
        return None
    cleaned = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    try:
        value = json.loads(cleaned)
    except ValueError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(cleaned[start : end + 1])
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


_TRACKING_PARAMS = re.compile(r"^(utm_|fbclid$|gclid$|mc_|ref$|source$)")


def url_key(url: str) -> str:
    """Stable key for one opportunity page, so it is not posted twice."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname.lower().removeprefix("www.")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query) if not _TRACKING_PARAMS.match(k.lower())))
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", host, path, query, ""))


def _parse_deadline(value) -> date | None:
    try:
        return datetime.strptime(str(value or "").strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _fit(value) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def clean_opportunities(raw, *, today: date, min_fit: float, posted_keys: set[str], seen_keys: set[str] | None = None) -> list[dict]:
    """Keep only open, well-formed, strongly aligned opportunities not posted recently."""
    seen = seen_keys if seen_keys is not None else set()
    kept = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        key = url_key(url)
        title = _clip(item.get("title"), 120)
        if not key or not url.startswith("https://") or not title or key in posted_keys or key in seen:
            continue
        if item.get("open_now") is not True or _fit(item.get("fit")) < min_fit:
            continue
        deadline = _parse_deadline(item.get("deadline"))
        if deadline is None and item.get("rolling") is not True:
            continue
        if deadline is not None and deadline < today + timedelta(days=MIN_DAYS_TO_DEADLINE):
            continue
        kind = item.get("kind") if item.get("kind") in OPPORTUNITY_KINDS else "other"
        seen.add(key)
        kept.append({
            "key": key,
            "url": url,
            "title": title,
            "provider": _clip(item.get("provider"), 80),
            "kind": kind,
            "amount": _clip(item.get("amount"), 60),
            "deadline": deadline.isoformat() if deadline else "",
            "summary": _clip(item.get("summary"), 160),
            "eligibility": _clip(item.get("eligibility"), 240),
            "fit": _fit(item.get("fit")),
            "why_fit": _clip(item.get("why_fit"), 140),
        })
    kept.sort(key=lambda row: row["fit"], reverse=True)
    return kept


def apply_matches(opportunities: list[dict], output: dict | None, candidates: dict[str, dict], *, min_fit: float, max_extra: int) -> list[dict]:
    """Attach other strongly matching startups to each opportunity."""
    extra: dict[int, list[tuple[float, str, str]]] = {}
    rows = (output or {}).get("matches")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        index, company_id = row.get("opportunity_index"), str(row.get("company_id") or "")
        if not isinstance(index, int) or not 0 <= index < len(opportunities) or company_id not in candidates:
            continue
        if _fit(row.get("fit")) < min_fit:
            continue
        extra.setdefault(index, []).append((_fit(row.get("fit")), company_id, _clip(row.get("reason"), 100)))
    items = []
    for index, item in enumerate(opportunities):
        startups = list(item.get("startups") or [])
        taken = {s["company_id"] for s in startups}
        for _fit_value, company_id, reason in sorted(extra.get(index, []), key=lambda r: r[0], reverse=True):
            if company_id in taken or len(startups) >= 1 + max_extra:
                continue
            taken.add(company_id)
            startup = candidates[company_id]
            startups.append({"company_id": company_id, "name": startup["name"], "mentions": startup.get("mentions", []), "reason": reason})
        items.append({**item, "startups": startups})
    return items


def choose_picks(candidates: list[dict], last_researched: dict[str, str], count: int) -> list[dict]:
    """Never-researched startups first, then the longest since their last scan."""
    def order(c):
        last = last_researched.get(c["company_id"])
        return (last is not None, last or "", c.get("created_at") or "", c["company_id"])

    return sorted(candidates, key=order)[: max(0, count)]


def slack_escape(value: str) -> str:
    return str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _who(startup: dict) -> str:
    mentions = " ".join(f"<@{m}>" for m in (startup.get("mentions") or [])[:MAX_MENTIONS_PER_STARTUP])
    name = f"*{slack_escape(startup['name'])}*"
    return f"{mentions} ({name})" if mentions else name


def _when(item: dict) -> str:
    deadline = _parse_deadline(item.get("deadline"))
    if deadline:
        return "closes " + deadline.strftime("%d %b %Y").lstrip("0")
    return "open now, rolling"


def format_message(run_date: date, items: list[dict]) -> dict:
    """Slack text and blocks, in the same shape as Roo's daily jobs post."""
    label = run_date.strftime("%A, %d %B %Y").replace(" 0", " ")
    noun = "opportunity" if len(items) == 1 else "opportunities"
    title = f"{len(items)} grant + free {noun} for MLAI startups · {label}"
    sections = []
    for rank, item in enumerate(items, start=1):
        details = " · ".join(part for part in (slack_escape(item.get("amount")), _when(item)) if part)
        lines = [
            f"*{rank}. <{item['url']}|{slack_escape(item['title'])}>* — {slack_escape(item['provider'])}",
            f"{slack_escape(item.get('summary'))}" + (f" ({details})" if details else ""),
        ]
        for startup in item.get("startups") or []:
            lines.append(f"• {_who(startup)}: {slack_escape(startup.get('reason'))}")
        sections.append("\n".join(lines))
    footer = "Roo checks a couple of startups a day for grants and free offers. Have a look, and ask in the thread if you want help applying."
    text = "\n\n".join([title, *sections, footer])
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": title, "emoji": True}}]
    blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": section}} for section in sections]
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    return {"text": text, "blocks": blocks}


def dm_text(startup_name: str, items: list[dict], permalink: str) -> str:
    """Short pointer for a tagged founder who is not in the channel."""
    links = ", ".join(f"<{item['url']}|{slack_escape(item['title'])}>" for item in items)
    where = f"<{permalink}|#help-and-startup-support>" if permalink else "#help-and-startup-support"
    return (f"Hi! I found something that looks like a strong fit for {slack_escape(startup_name)}: {links}. "
            f"More detail, and other startups it suits, in {where}.")
