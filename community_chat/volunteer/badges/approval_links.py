"""Badges granted when a committee member approves a piece of work.

``services.decision()`` calls ``link_grant`` after a human (non-automatic)
approval and ``unlink_grant`` when that approval is reversed, inside its own
transaction and member lock. ``link_grant`` runs only while
``COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED`` is on (default off);
``unlink_grant`` runs on every reversal, so a grant linked while the flag was
on (or by the backfill) is revoked even after the flag is turned off.

Automatic approvals (boosts, intros, answers, merch, first events) never feed
these badges. Badges those actions earn come from rules.
"""

import logging
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from ..access import community_id
from ..models import VolunteerRecognition, VolunteerSourceReceipt
from . import keys
from .catalogue import definition
from .grants import BadgeGrantError, grant_badge, revoke_badge

logger = logging.getLogger(__name__)
MELBOURNE = ZoneInfo("Australia/Melbourne")

# VolunteerRecognition.action_key -> catalogue badge id.
APPROVAL_LINKS = {
    "coworking_induction": "hello.induct",
    "volunteer_event": "event.crew",
    "report_bug": "build.report",
    "test_product": "build.qa",
    "event_recap": "content.recap",
    "newsletter_article": "content.article",
    "fix_bug": "build.bug",
}
# Actions whose badge also needs the reviewer's "website fix, merged" tick.
NEEDS_WEBSITE_FIX_MERGED = frozenset({"fix_bug"})
REVERSED_REASON = "recognition_reversed"


def approval_grants_enabled():
    """``COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED``, read from settings."""
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED", False))


def _human_approval(record):
    """The latest approve entry in ``record.review_history`` when a person made it, else None."""
    history = record.review_history
    if isinstance(history, list):
        for entry in reversed(history):
            if isinstance(entry, dict) and entry.get("decision") == "approve":
                if entry.get("automatic") is False or ("automatic" not in entry and entry.get("actor_id")):
                    return entry
                break
    return None


def badge_for(record, *, website_fix_merged=None):
    """The badge ``record`` earns, or None when it has no approval made by a person.

    ``website_fix_merged`` is the reviewer's tick for ``fix_bug``; when None it
    is read from the record's latest approval entry.
    """
    badge_id = APPROVAL_LINKS.get(record.action_key)
    entry = _human_approval(record)
    if badge_id is None or entry is None:
        return None
    if record.action_key in NEEDS_WEBSITE_FIX_MERGED:
        if website_fix_merged is None:
            website_fix_merged = entry.get("website_fix_merged")
        if website_fix_merged is not True:
            return None
    return badge_id


def _public_reason(badge_id):
    criterion = (definition(badge_id) or {}).get("criterion", "")
    return criterion.strip()[:280]


def _grant_row(user, badge_id):
    return VolunteerSourceReceipt.objects.select_for_update().filter(
        community=community_id(), source_key=keys.grant_key(user.pk, badge_id), origin=keys.ORIGIN,
        kind=keys.GRANT_KIND, actor_id=user.pk,
    ).first()


def _relink(row, record, action):
    """Point an engine grant at ``record`` and note the change in its history."""
    metadata = dict(row.metadata)
    metadata["history"] = [*metadata.get("history", []), dict(
        action=action, status=row.status, at=timezone.now().isoformat(),
        from_recognition_id=metadata.get("recognition_id"), recognition_id=str(record.pk),
    )]
    metadata["recognition_id"] = str(record.pk)
    row.metadata = metadata
    row.recognition = record
    row.save(update_fields=["metadata", "recognition", "updated_at"])


def link_grant(user, record, *, website_fix_merged=None):
    """Grant the badge linked to an approved, human-reviewed ``record``. Returns a GrantResult or None.

    Call inside ``decision()``'s transaction, after the member lock. A grant
    that comes back (``reactivated``) is linked to this approval.
    """
    if record.status != "approved":
        return None
    badge_id = badge_for(record, website_fix_merged=website_fix_merged)
    if badge_id is None or definition(badge_id) is None:
        return None
    try:
        result = grant_badge(
            user, badge_id, source="approval", recognition=record,
            awarded_on=timezone.localtime(record.occurred_at, MELBOURNE).date(),
            evidence_ref=f"volunteer.recognition:{record.pk}",
            public_reason=_public_reason(badge_id),
        )
    except BadgeGrantError as exc:
        # A badge problem must never undo the approval and its Roo.
        logger.warning("approval badge not granted badge=%s recognition=%s code=%s", badge_id, record.pk, exc.code)
        return None
    if result.status == "reactivated":
        row = _grant_row(user, badge_id)
        if row is not None and row.recognition_id != record.pk:
            _relink(row, record, "relinked")
    return result


def _replacement(user, record, badge_id):
    """Another approved, human-reviewed recognition of this member that earns ``badge_id``."""
    actions = [action for action, linked in APPROVAL_LINKS.items() if linked == badge_id]
    for other in VolunteerRecognition.objects.filter(
        community=community_id(), user=user, status="approved", action_key__in=actions,
    ).exclude(pk=record.pk).order_by("occurred_at", "pk"):
        if badge_for(other) == badge_id:
            return other
    return None


def unlink_grant(user, record):
    """On reversal of ``record``, revoke only the grant linked to it. True when the grant changed.

    A grant from another source (the reviewed import, another recognition) is
    untouched. When another approved piece of the member's work still earns
    the badge, the grant moves to that approval instead of being revoked.
    """
    badge_id = APPROVAL_LINKS.get(record.action_key)
    if badge_id is None:
        return False
    row = _grant_row(user, badge_id)
    if row is None or row.status != keys.AWARDED or row.recognition_id != record.pk:
        return False
    if not keys.is_engine_row(row.metadata):
        return False
    other = _replacement(user, record, badge_id)
    if other is not None:
        _relink(row, other, "relinked_on_reversal")
        return True
    return revoke_badge(user, badge_id, reason_code=REVERSED_REASON, recognition=record)
