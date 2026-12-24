"""Who may earn a badge: one filter used by ``grant_badge`` and ``propose_badge``.

A user is eligible when they are active, have no open deletion request, are not
banned, are not ``is_staff`` (unless the badge's ``staff_ok`` is true), and are
not a placeholder or synthetic account. Test organisations are excluded by the
startup rules themselves (``TEST_ORG``).
"""

from django.conf import settings
from django.contrib.auth import get_user_model

from .catalogue import definition

INACTIVE = "inactive"
DELETING = "deleting"
BANNED = "banned"
STAFF = "staff"
PLACEHOLDER = "placeholder"
SYNTHETIC = "synthetic"
TEST_ORG = "test_org"
UNKNOWN_BADGE = "unknown_badge"
REASONS = (INACTIVE, DELETING, BANNED, STAFF, PLACEHOLDER, SYNTHETIC, TEST_ORG)


def synthetic_ids():
    """Account tokens (``community_chat_profile_id``) of synthetic and test accounts.

    Both store test lists are synthetic, independent of purchase activity.
    """
    tokens = (
        *(getattr(settings, "APPLE_IAP_SANDBOX_ACCOUNT_TOKENS", ()) or ()),
        *(getattr(settings, "MLAI_PLAY_TEST_ACCOUNT_TOKENS", ()) or ()),
    )
    return frozenset(str(token).strip().lower() for token in tokens if str(token).strip())


def ineligible_ids(user_ids, *, staff_ok=False, verified_placeholder_aliases=()):
    """Map each ineligible user id to its first reason code.

    One query per condition (accounts, deletion requests, bans), never one per
    user. Unknown ids are reported as ``inactive``. Staff accounts are
    ineligible unless ``staff_ok`` is true.
    """
    from community_chat.models import AccountDeletionRequest
    from core.models import AccountBan
    from mentoring.models import is_placeholder_email

    ids = {int(uid) for uid in user_ids}
    if not ids:
        return {}
    rows = {
        row["pk"]: row for row in get_user_model().objects.filter(pk__in=ids).values(
            "pk", "is_active", "is_staff", "email", "community_chat_profile_id",
        )
    }
    deleting = set(AccountDeletionRequest.objects.filter(user_id__in=ids).exclude(
        status=AccountDeletionRequest.Status.COMPLETED,
    ).values_list("user_id", flat=True))
    banned = set(AccountBan.objects.filter(user_id__in=ids, revoked_at__isnull=True)
                 .values_list("user_id", flat=True))
    synthetic = synthetic_ids()
    result = {}
    for uid in sorted(ids):
        row = rows.get(uid)
        if row is None or not row["is_active"]:
            result[uid] = INACTIVE
        elif uid in deleting:
            result[uid] = DELETING
        elif uid in banned:
            result[uid] = BANNED
        elif row["is_staff"] and not staff_ok:
            result[uid] = STAFF
        elif uid not in verified_placeholder_aliases and is_placeholder_email(row["email"]):
            result[uid] = PLACEHOLDER
        elif str(row["community_chat_profile_id"]).lower() in synthetic:
            result[uid] = SYNTHETIC
    return result


def eligible(user, badge_id):
    """``(True, None)`` when ``user`` may earn ``badge_id``, else ``(False, reason)``."""
    entry = definition(badge_id)
    if entry is None:
        return False, UNKNOWN_BADGE
    reason = ineligible_ids([user.pk], staff_ok=entry["staff_ok"]).get(user.pk)
    return reason is None, reason
