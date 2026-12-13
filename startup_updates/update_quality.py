"""Quality score for a shared Pulse update, used to pick Featured startups.

The score reads only what a community reader sees (the shared projection), so
private evidence and stripped financial sentences can never earn points. It is
a fixed rubric with no model call: the same revision always scores the same.

The rubric gives up to 100 points:

* 75 for the story a mentor or investor needs. Each section earns its points
  in proportion to its length up to a modest target, so a complete update
  wins and padding earns nothing extra.
* 15 for growth evidence (shared metrics and the financial chart).
* 10 for specifics (numbers in the story).

When a model has judged the update (``update_quality_model``), the score is 60
per cent the model's marks and 40 per cent the rubric. The rubric stays in the
blend so the result is stable, and an update the rubric finds nearly empty can
never be featured whatever a model says about it.

An update drafted through the founder's own AI, or by MLAI's AI from connected
tools, then has its score raised by up to 15 per cent. The bonus multiplies the
score, so it lifts a good update and cannot rescue a thin one.

Founders see the result as a grade: S, A, B or C. Featured needs an A or S.
"""
from __future__ import annotations

import re

# (grade, lowest score, what the founder is told it means)
GRADES = (
    ("S", 85, "Standout. The kind of update mentors and investors remember."),
    ("A", 70, "Strong. Clear enough for a mentor or investor to act on."),
    ("B", 50, "Solid start. A few gaps keep readers from seeing the full month."),
    ("C", 0, "Thin. Readers will struggle to see what happened or how to help."),
)
FEATURED_MINIMUM = 70  # an A
RUBRIC_FLOOR = 30  # below this the rubric alone rules an update out of Featured
MODEL_WEIGHT = 60
MARK_KEYS = ("whatTheyDid", "growth", "challenges", "direction", "usefulness")
MARK_MAXIMUM = 4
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


def grade_for(score) -> tuple[str, str]:
    """The letter grade and its meaning for a score."""
    for grade, minimum, meaning in GRADES:
        if score >= minimum:
            return grade, meaning
    return GRADES[-1][0], GRADES[-1][2]


def model_score(marks) -> int | None:
    """Scale a model's five 0-4 marks to 100, or None when they are unusable."""
    if not isinstance(marks, dict):
        return None
    values = [marks.get(key) for key in MARK_KEYS]
    if any(isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MARK_MAXIMUM for value in values):
        return None
    return round(sum(values) * 100 / (MARK_MAXIMUM * len(MARK_KEYS)))


def score_update(shared: dict, *, memo=None, has_run: bool = False, source_providers=(), marks=None) -> dict:
    """Score one shared update payload. Returns the score and what is missing.

    ``marks`` are a model's judgement of the same payload, when there is one.
    """
    seen: set[str] = set()
    story = 0.0
    missing = []
    for field, points, target, name in SECTIONS:
        share = _section_share(_words(shared.get(field)), target, seen)
        story += points * share
        if share < 0.5:
            missing.append({"section": field, "label": name})

    metrics = shared.get("metrics")
    metric_count = len([value for value in metrics.values() if value not in (None, "")]) if isinstance(metrics, dict) else 0
    growth = {0: 0, 1: 5, 2: 8}.get(metric_count, 10)
    if shared.get("financialChart") or shared.get("financialHistory"):
        growth += 5
    if growth < 10:
        missing.append({"section": "metrics", "label": "metrics that show growth"})

    narrative = " ".join(str(shared.get(field) or "") for field in ("summary", "highlights", "challenges", "next30Days"))
    numbers = set(_NUMBER.findall(narrative)) | set(_METRIC_TOKEN.findall(narrative))
    specifics = min(10.0, 2.5 * len(numbers))
    if specifics < 5:
        missing.append({"section": "highlights", "label": "numbers in the story"})

    rubric = story + growth + specifics
    judged = model_score(marks)
    base = rubric if judged is None else (judged * MODEL_WEIGHT + rubric * (100 - MODEL_WEIGHT)) / 100
    source, bonus = written_with(memo, has_run=has_run, source_providers=source_providers)
    score = min(100, round(base * (100 + bonus) / 100))
    grade, meaning = grade_for(score)
    return {
        "score": score,
        "grade": grade,
        "meaning": meaning,
        "baseScore": round(base),
        "rubricScore": round(rubric),
        "modelScore": judged,
        "judgedBy": "rubric" if judged is None else "model",
        "bonusPercent": bonus,
        "writtenWith": source,
        "featuredMinimum": FEATURED_MINIMUM,
        "eligible": score >= FEATURED_MINIMUM and rubric >= RUBRIC_FLOOR,
        "missing": missing,
    }


def score_draft(draft, shared: dict, *, published=True, marks=None) -> dict:
    """Score a stored update from its shared payload and its drafting history."""
    revision = getattr(draft, "published_revision" if published else "current_revision", None)
    memo = getattr(revision, "structured_memo", None) or {}
    if "selected_input_sources" in memo:
        providers = memo["selected_input_sources"]
    else:
        snapshot = getattr(revision, "snapshot", None)
        providers = (getattr(snapshot, "payload", None) or {}).get("source_providers") or []
    return score_update(shared, memo=memo, has_run=bool(getattr(draft, "run_id", None)), source_providers=providers, marks=marks)


CONSISTENCY_LIFT = 3  # per extra reporting month shared in the window
CONSISTENCY_MONTHS = 2


def pick_featured(scored, *, limit=FEATURED_LIMIT):
    """Featured startups, strongest first, each with its newest shared update.

    ``scored`` is (organization id, reporting month, report, value) in feed
    order, newest first. A startup stands on its newest update, because that is
    the one a reader lands on: it must be eligible (an A or S the rubric does
    not rule out). Sharing in more of the recent months lifts the rank a little.
    The sort is stable, so equal ranks keep the more recent startup first.
    """
    newest, months = {}, {}
    for position, (organization_id, month, report, value) in enumerate(scored):
        months.setdefault(organization_id, set()).add(month)
        newest.setdefault(organization_id, (position, report, value))
    ranked = []
    for organization_id, (position, report, value) in newest.items():
        if not report["eligible"]:
            continue
        extra = min(CONSISTENCY_MONTHS, len(months[organization_id]) - 1)
        ranked.append((-(report["score"] + CONSISTENCY_LIFT * extra), position, organization_id, value))
    ranked.sort(key=lambda item: item[:2])
    return [(organization_id, value) for _rank, _position, organization_id, value in ranked[:limit]]


def featured_since(today):
    """First day of the oldest reporting month that can be featured."""
    index = today.year * 12 + today.month - 1 - FEATURED_MONTHS
    return today.replace(year=index // 12, month=index % 12 + 1, day=1)


BENEFITS = (
    "Featured on Startup Pulse, where the whole community starts reading.",
    "More mentors offer help when they can see what you did and where you are stuck.",
    "Investors follow startups that report clearly, month after month.",
    "A run of strong updates is a record you can point to when you raise.",
)


def founder_feedback(report: dict, *, tip: str = "", standing=None) -> dict:
    """What the startup's own team is shown with the grade. Never sent to readers."""
    suggestions = [{"section": item["section"], "text": f"Add {item['label']}."} for item in report["missing"][:3]]
    if tip:
        suggestions = [{"section": None, "text": tip}, *suggestions][:3]
    if not report["writtenWith"] and report["grade"] != "S":
        suggestions.append({"section": "sources", "text":
            "Draft with your own AI, or connect your tools and let MLAI draft it, to lift your score by up to 15%."})
    return {
        "grade": report["grade"],
        "score": report["score"],
        "meaning": report["meaning"],
        "canBeFeatured": report["eligible"],
        "judgedBy": report["judgedBy"],
        "writtenWith": report["writtenWith"],
        "bonusPercent": report["bonusPercent"],
        "benefits": list(BENEFITS),
        "suggestions": suggestions,
        "standing": standing,
        "grades": [{"grade": grade, "from": minimum, "meaning": meaning} for grade, minimum, meaning in GRADES],
    }
