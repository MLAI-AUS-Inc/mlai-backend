"""Stored Pulse quality scores: judged once per revision, read by Featured.

A revision is judged by the model at most once per prompt version. The grade
view stores what it judged for the founder's draft, and the Pulse sweep scores
shared updates that have no stored score yet, retrying a failed model call a
few times with growing waits. Readers never see a score.
"""

import logging
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from startup_updates import update_quality, update_quality_model
from startup_updates.models import MonthlyUpdateQuality

from .presentation import update_payload
from .publication import approved_updates

logger = logging.getLogger(__name__)

MODEL_ATTEMPTS = 3
RETRY_MINUTES = (10, 60, 360)
SWEEP_JUDGED = 4  # model calls per sweep tick
SWEEP_SCORED = 50  # rubric-only rows per sweep tick
SWEEP_MODEL_TIMEOUT = 20
STANDING_MINIMUM = 10  # stored shared scores needed before comparing
CACHE_SECONDS = 7 * 24 * 60 * 60


def cache_key(revision) -> str:
    return (f"pulse-grade:{update_quality_model.PROMPT_VERSION}:"
        f"{update_quality_model.model_name()}:{revision.content_hash}")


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
    """Store the score of one revision. A failed model call is retried later."""
    now = now or timezone.now()
    row = MonthlyUpdateQuality.objects.filter(revision=revision).first()
    stale = row is not None and row.model_score is not None and not _current(row)
    attempts = (0 if row is None or stale else row.attempts) + (1 if failed or judgement else 0)
    wait = RETRY_MINUTES[min(attempts, len(RETRY_MINUTES)) - 1] if failed and attempts else None
    values = {
        "score": report["score"], "rubric_score": report["rubricScore"], "model_score": report["modelScore"],
        "grade": report["grade"], "marks": (judgement or {}).get("marks") or {}, "tip": (judgement or {}).get("tip", ""),
        "model": update_quality_model.model_name() if judgement else "",
        "prompt_version": update_quality_model.PROMPT_VERSION if judgement else 0,
        "attempts": attempts,
        "next_attempt_at": now + timedelta(minutes=wait) if wait and attempts < MODEL_ATTEMPTS else None,
    }
    MonthlyUpdateQuality.objects.update_or_create(revision=revision, defaults=values)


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
    """Score recent shared updates that have no current stored score.

    With the model on, also judges rows it has not judged (retrying failures
    after a wait, at most three times) and rows judged by an older prompt or
    model. One bad row never stops the rest.
    """
    now = now or timezone.now()
    since = update_quality.featured_since(timezone.localdate())
    shared = approved_updates("community", "public").filter(month__gte=since)
    if update_quality_model.enabled():
        due = Q(published_revision__quality__isnull=True) | Q(
            published_revision__quality__model_score__isnull=True,
            published_revision__quality__attempts__lt=MODEL_ATTEMPTS,
        ) & (Q(published_revision__quality__next_attempt_at__isnull=True)
            | Q(published_revision__quality__next_attempt_at__lte=now)) | Q(
            published_revision__quality__model_score__isnull=False,
        ) & ~Q(
            published_revision__quality__model=update_quality_model.model_name(),
            published_revision__quality__prompt_version=update_quality_model.PROMPT_VERSION,
        )
        limit = SWEEP_JUDGED
    else:
        due, limit = Q(published_revision__quality__isnull=True), SWEEP_SCORED
    rows = list(shared.filter(due).order_by("-month", "-pk")[:limit])
    scored = judged = failures = 0
    for row in rows:
        try:
            value = update_payload(row, published=True, community=True)
            judgement, failed = judgement_for(row.published_revision, value, timeout=SWEEP_MODEL_TIMEOUT)
            report = update_quality.score_draft(row, value, marks=(judgement or {}).get("marks"))
            save(row.published_revision, report, judgement, failed=failed, now=now)
            scored += 1
            judged += judgement is not None
            failures += failed
        except Exception as exc:  # noqa: BLE001
            failures += 1
            logger.warning("pulse_quality_sweep_row_failed draft=%s error=%s", row.pk, type(exc).__name__)
    return {"status": "completed", "scored": scored, "judged": judged, "failed": failures}
