"""Slack user id to MLAI account, for Roo's internal badge calls (B13, B14).

The account's own ``slack_id`` first, then an active points-admin row's
``user`` (the link Admin → Users and teams keeps), then a verified, unrevoked
Slack identity link. Only active accounts. Never an email lookup.
"""

from django.contrib.auth import get_user_model

from .recipients import SLACK_USER_ID


def account_for_slack_id(slack_id):
    """The active account for ``slack_id``, or None. At most three queries."""
    from integrations.models import CommunityBridgeIdentityLink
    from roo.models import PointsAdmin

    value = str(slack_id or "").strip()
    if not SLACK_USER_ID.fullmatch(value):
        return None
    users = get_user_model().objects.filter(is_active=True)
    found = users.filter(slack_id=value).first()
    if found is not None:
        return found
    user_id = (PointsAdmin.objects.filter(slack_user_id=value, is_active=True, user__isnull=False)
               .values_list("user_id", flat=True).first())
    if user_id is None:
        user_id = (CommunityBridgeIdentityLink.objects.filter(
            slack_user_id=value, user__isnull=False, verified_at__isnull=False, revoked_at__isnull=True,
        ).order_by("pk").values_list("user_id", flat=True).first())
    return users.filter(pk=user_id).first() if user_id is not None else None
