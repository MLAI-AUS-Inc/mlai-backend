"""Low-cardinality booking timings. Never include request or provider data."""
from contextlib import contextmanager
import logging
from time import monotonic

from django.utils import timezone

logger = logging.getLogger(__name__)


def _emit(stage, seconds, outcome):
    logger.info("mentor_booking stage=%s duration_ms=%d outcome=%s",
                stage, max(0, round(seconds * 1000)), outcome)


def age(stage, created_at):
    """Measure from the durable outbox insert, immediately before commit."""
    _emit(stage, (timezone.now() - created_at).total_seconds(), "ok")


@contextmanager
def measure(stage):
    started = monotonic()
    try:
        yield
    except Exception:
        _emit(stage, monotonic() - started, "error")
        raise
    else:
        _emit(stage, monotonic() - started, "ok")
