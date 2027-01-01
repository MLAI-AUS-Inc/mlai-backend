"""Tell staff about a Security check payment that stays open for too long.

A paused check keeps its payment open for up to seven days, so that the founder
can carry on without paying twice. Then the scanner settles it. A payment that is
still open a day later could not be settled: its points are held, and the founder
can't check that project again until it closes.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .cybertest_checkout import is_sponsored
from .cybertest_models import CybertestCheckout

logger = logging.getLogger(__name__)
OPEN_FOR = timedelta(days=8)
REMIND_SECONDS = 7 * 86400
RETRY_SECONDS = 3600
BATCH = 20


def open_payments(now=None):
    """Live payments that nobody settled within eight days, oldest first.

    A check sold at the old flat price has no phase. It never settles when it
    succeeds, so it is not stuck.
    """
    return CybertestCheckout.objects.filter(
        test_mode=False, status__in=('charged', 'started'), audit_id__isnull=False,
        settlement__isnull=True, phase_contract__phase__isnull=False,
        created_at__lte=(now or timezone.now()) - OPEN_FOR).order_by('created_at', 'pk')


def _text(row, days):
    """The receipt number only: never the founder, the company or the project."""
    held = 'It holds no points' if is_sponsored(row) else f'It holds {row.points} Roo points'
    blocked = 'another deeper check' if row.phase_contract.get('phase') == 'upgrade' else 'a new check of that project'
    return (f':warning: A Security check payment has been open for {days} days. {held} and blocks {blocked}. '
            f"Receipt `{row.pk}`: the scanner's log says why it could not be settled.")


def _post(text):
    """Whether staff were told. Without an ops channel the log line is all there is."""
    channel = str(getattr(settings, 'CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID', '') or '').strip()
    if not channel:
        return None
    try:
        from integrations.services.slack import SlackService
        from mlai.staging_integrations import require_staging_capability
        require_staging_capability('slack')
        sent, _ = SlackService.send_message(channel, text)
        return bool(sent)
    except Exception as exc:  # noqa: BLE001 - a failed alert is retried, never raised into the scheduler
        logger.warning('cybertest_payment_open alert failed error_type=%s', type(exc).__name__)
        return False


def report(now=None):
    """Scheduled runner: one alert for each stuck payment, repeated weekly until it closes."""
    now = now or timezone.now()
    rows, told = list(open_payments(now)[:BATCH]), 0
    for row in rows:
        key = f'cybertest:payment-open:{row.pk}'
        if not cache.add(key, True, REMIND_SECONDS):
            continue
        days = (now - row.created_at).days
        logger.error('cybertest_payment_open checkout=%s days=%s', row.pk, days)
        posted = _post(_text(row, days))
        if posted is False:
            cache.set(key, True, RETRY_SECONDS)
        told += int(bool(posted))
    return {'status': 'completed', 'open': len(rows), 'told': told}
