"""Quality score for a shared Pulse update, used to pick Featured startups.

The score reads only what a community reader sees (the shared projection), so
private evidence and stripped financial sentences can never earn points. It is
a fixed rubric with no model call: the same revision always scores the same.

Up to 100 points:

* 75 for the story a mentor or investor needs. Each section earns its points
  in proportion to its length up to a modest target, so a complete update
  wins and padding earns nothing extra.
* 15 for growth evidence (shared metrics and the financial chart).
* 10 for specifics (numbers in the story).

An update drafted through the founder's own AI, or by MLAI's AI from connected
tools, then has its score raised by up to 15 per cent. The bonus multiplies the
score, so it lifts a good update and cannot rescue a thin one.
"""
from __future__ import annotations

import re

FEATURED_MINIMUM = 60
FEATURED_LIMIT = 6
FEATURED_MONTHS = 3
MANUAL_SOURCES = {"manual_documents", "manual", ""}

# (shared field, points, words for full points, founder-facing name)
SECTIONS = (
    ("summary", 10, 25, "summary"),
    ("highlights", 20, 60, "what you did this month"),
    ("challenges", 15, 30, "challenges"),
    ("next30Days", 10, 25, "next 30 days"),
    ("asks", 8, 12, "asks"),
    ("learnings", 7, 20, "learnings"),
    ("startupOverview", 5, 12, "what your startup does"),
)
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’%-]*")
_NUMBER = re.compile(r"(?<![A-Za-z])\d[\d,.]*%?")
_METRIC_TOKEN = re.compile(r"\{\{metric:[A-Za-z0-9_.-]+\}\}")


def _words(value) -> list[str]:
    return [word.lower() for word in _WORD.findall(value)] if isinstance(value, str) else []


def _section_share(words: list[str], target: int, seen: set[str]) -> float:
    """Share of a section's points: length up to the target, never padding.

    Text repeated from an earlier section, or the same few words over and over,
    earns nothing.
    """
    if not words:
        return 0.0
    fingerprint = " ".join(words)
    if fingerprint in seen:
        return 0.0
    seen.add(fingerprint)
    # Judge repetition on the opening only: long honest prose repeats common words.
    opening = words[:60]
    if len(opening) >= 12 and len(set(opening)) / len(opening) < 0.3:
        return 0.0
    return min(1.0, len(words) / target)


def written_with(memo, *, has_run: bool, source_providers) -> tuple[str | None, int]:
    """How the update was drafted, and the bonus in per cent."""
    memo = memo if isinstance(memo, dict) else {}
    if (memo.get("_agent_provenance") or {}).get("kind") == "agent_supplied":
        return "own_ai", 15
    connected = {str(item) for item in source_providers or [] if item} - MANUAL_SOURCES
    if has_run and connected:
        return "mlai_ai", 15 if len(connected) >= 2 else 10
    return None, 0


def score_update(shared: dict, *, memo=None, has_run: bool = False, source_providers=()) -> dict:
    """Score one shared update payload. Returns the score and what is missing."""
    seen: set[str] = set()
    story = 0.0
    missing = []
    for field, points, target, name in SECTIONS:
        share = _section_share(_words(shared.get(field)), target, seen)
        story += points * share
        if share < 0.5:
            missing.append(name)

    metrics = shared.get("metrics")
    metric_count = len([value for value in metrics.values() if value not in (None, "")]) if isinstance(metrics, dict) else 0
    growth = {0: 0, 1: 5, 2: 8}.get(metric_count, 10)
    if shared.get("financialChart") or shared.get("financialHistory"):
        growth += 5
    if growth < 10:
        missing.append("metrics that show growth")

    narrative = " ".join(str(shared.get(field) or "") for field in ("summary", "highlights", "challenges", "next30Days"))
    numbers = set(_NUMBER.findall(narrative)) | set(_METRIC_TOKEN.findall(narrative))
    specifics = min(10.0, 2.5 * len(numbers))
    if specifics < 5:
        missing.append("numbers in the story")

    base = story + growth + specifics
    source, bonus = written_with(memo, has_run=has_run, source_providers=source_providers)
    score = min(100, round(base * (100 + bonus) / 100))
    return {
        "score": score,
        "baseScore": round(base),
        "bonusPercent": bonus,
        "writtenWith": source,
        "featuredMinimum": FEATURED_MINIMUM,
        "eligible": score >= FEATURED_MINIMUM,
        "missing": missing,
    }


def score_draft(draft, shared: dict, *, published=True) -> dict:
    """Score a stored update from its shared payload and its drafting history."""
    revision = getattr(draft, "published_revision" if published else "current_revision", None)
    memo = getattr(revision, "structured_memo", None) or {}
    if "selected_input_sources" in memo:
        providers = memo["selected_input_sources"]
    else:
        snapshot = getattr(revision, "snapshot", None)
        providers = (getattr(snapshot, "payload", None) or {}).get("source_providers") or []
    return score_update(shared, memo=memo, has_run=bool(getattr(draft, "run_id", None)), source_providers=providers)


def pick_featured(scored, *, limit=FEATURED_LIMIT):
    """Best eligible update per startup, strongest first.

    ``scored`` is (organization id, score, value) in feed order, newest first.
    The sort is stable, so equal scores keep the newer update first.
    """
    best = {}
    for position, (organization_id, score, value) in enumerate(scored):
        if score < FEATURED_MINIMUM:
            continue
        current = best.get(organization_id)
        if current is None or score > current[0]:
            best[organization_id] = (score, position, value)
    ranked = sorted(best.values(), key=lambda item: (-item[0], item[1]))
    return [value for _score, _position, value in ranked[:limit]]


def featured_since(today):
    """First day of the oldest reporting month that can be featured."""
    index = today.year * 12 + today.month - 1 - FEATURED_MONTHS
    return today.replace(year=index // 12, month=index % 12 + 1, day=1)
