"""Viewer-specific access to approved Pulse revisions, including older posts."""
import logging

from django.core.cache import cache
from django.db.models import Q

from founder_tools import update_viewers
from founder_tools.membership import companies_for_user
from roo.models import PointsAdmin

logger = logging.getLogger(__name__)

# Observe volume across the feed, startup pages, Featured and single reads.
# Count disclosures, including repeat reads. This is an alert, not an access grant.
READ_WINDOW_SECONDS = 300
BULK_READ_THRESHOLD = 150


def restrict_shared_updates(rows, user):
    """Scope matching publication receipts before ranking, counting or pagination."""
    if not (getattr(user, "is_authenticated", False) and getattr(user, "is_active", False)
            and getattr(user, "pk", None)):
        return rows.none()
    # These are live account links. Staff privileges, rank, applications and
    # Private invitations never confer access to the committee audience.
    if (PointsAdmin.objects.filter(user=user, is_active=True, role="committee").exists()
            or update_viewers.is_active_mentor(user)):
        return rows
    own = companies_for_user(user).values("organization_id")
    return rows.filter(Q(published_revision__audience="public") | Q(organization_id__in=own))


def private_organizations(user):
    """Startups that shared their Private updates with this person, minus their own."""
    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    ids = update_viewers.organizations_shared_with(user)
    if not ids:
        return set()
    own = set(companies_for_user(user).exclude(organization_id__isnull=True).values_list("organization_id", flat=True))
    return ids - own


def record_restricted_reads(user, rows):
    """Warn once per account window without logging company names, text or update IDs."""
    count = sum(row.published_revision.audience != "public" for row in rows)
    if not count:
        return
    key = f"pulse:restricted-reads:{user.pk}"
    try:
        cache.add(key, 0, timeout=READ_WINDOW_SECONDS)
        total = cache.incr(key, count)
    except Exception:
        # Observability must never change permissions or the result of a read.
        logger.warning("pulse_read_counter_unavailable")
        return
    if total - count < BULK_READ_THRESHOLD <= total:
        logger.warning("pulse_bulk_read account_id=%s rows=%s window_seconds=%s",
                       user.pk, total, READ_WINDOW_SECONDS)
