"""Stored Pulse scores. Only a founder's explicit request may call OpenAI."""

import logging

from django.core.cache import cache
from django.utils import timezone

from startup_updates import update_quality, update_quality_model
from startup_updates.models import MonthlyUpdateQuality

from .presentation import update_payload
from .publication import approved_updates

logger = logging.getLogger(__name__)

SWEEP_SCORED = 50
STANDING_MINIMUM = 10  # stored shared scores needed before comparing
CACHE_SECONDS = 7 * 24 * 60 * 60


def cache_key(revision) -> str:
    return (f"pulse-grade:{update_quality_model.PROMPT_VERSION}:"
        f"{update_quality_model.model_name()}:{revision.pk}:{revision.content_hash}")


def _current(row) -> bool:
    return (row.model_score is not None and row.prompt_version == update_quality_model.PROMPT_VERSION
        and row.model == update_quality_model.model_name())


def stored_judgement(revision):
    """The stored model judgement for this revision, if it is current."""
    row = MonthlyUpdateQuality.objects.filter(revision=revision).first()
    if row is None or not _current(row):
        return None
    return {"marks": row.marks, "tip": row.tip}


def stored_marks(revision_ids) -> dict:
    """Current model marks by revision id, for ranking Featured."""
    ids = [pk for pk in revision_ids if pk]
    if not ids:
        return {}
    rows = MonthlyUpdateQuality.objects.filter(
        revision_id__in=ids, model_score__isnull=False,
        prompt_version=update_quality_model.PROMPT_VERSION, model=update_quality_model.model_name(),
    ).values_list("revision_id", "marks")
    return dict(rows)


def save(revision, report: dict, judgement, *, failed=False, now=None):
    """A local score must never replace feedback from a concurrent explicit request."""
    row = MonthlyUpdateQuality.objects.filter(revision=revision).first()
    stale = row is not None and row.model_score is not None and not _current(row)
    attempts = (0 if row is None or stale else row.attempts) + (1 if failed or judgement else 0)
    values = {
        "score": report["score"], "rubric_score": report["rubricScore"], "model_score": report["modelScore"],
        "grade": report["grade"], "marks": (judgement or {}).get("marks") or {}, "tip": (judgement or {}).get("tip", ""),
        "model": update_quality_model.model_name() if judgement else "",
        "prompt_version": update_quality_model.PROMPT_VERSION if judgement else 0,
        "attempts": attempts,
        "next_attempt_at": None,
    }
    if judgement:
        MonthlyUpdateQuality.objects.update_or_create(revision=revision, defaults=values)
    else:
        MonthlyUpdateQuality.objects.get_or_create(revision=revision, defaults=values)


def judgement_for(revision, value, *, timeout):
    """Cached, stored, or freshly judged marks. Returns (judgement, failed)."""
    if revision is None or not update_quality_model.enabled():
        return None, False
    key = cache_key(revision)
    judgement = cache.get(key) or stored_judgement(revision)
    if judgement is not None:
        return judgement, False
    judgement = update_quality_model.judge_or_none(value, timeout=timeout)
    if judgement is None:
        return None, True
    cache.set(key, judgement, CACHE_SECONDS)
    return judgement, False


def community_standing(score: int, *, today=None):
    """How this score compares with recent shared updates, out of ten.

    Compares only stored scores of updates already shared with the community
    or the public in the Featured window. Left out until there are enough.
    """
    since = update_quality.featured_since(today or timezone.localdate())
    scores = list(approved_updates("community", "public").filter(
        month__gte=since, published_revision__quality__isnull=False,
    ).values_list("published_revision__quality__score", flat=True))
    if len(scores) < STANDING_MINIMUM:
        return None
    below = sum(1 for other in scores if other < score)
    return {"strongerThanInTen": round(10 * below / len(scores))}


def sweep(now=None) -> dict:
    """Fill missing scores with MLAI rules only, including after failed requests."""
    since = update_quality.featured_since(timezone.localdate(now))
    shared = approved_updates("community", "public").filter(month__gte=since)
    rows = list(shared.filter(published_revision__quality__isnull=True).order_by("-month", "-pk")[:SWEEP_SCORED])
    scored = failures = 0
    for row in rows:
        try:
            value = update_payload(row, published=True, community=True)
            report = update_quality.score_draft(row, value)
            save(row.published_revision, report, None)
            scored += 1
        except Exception as exc:  # noqa: BLE001
            failures += 1
            logger.warning("pulse_quality_sweep_row_failed draft=%s error=%s", row.pk, type(exc).__name__)
    return {"status": "completed", "scored": scored, "judged": 0, "failed": failures}
