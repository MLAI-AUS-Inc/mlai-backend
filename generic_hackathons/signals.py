"""Record when members join hackathon teams (Auto+ badge capture, ``hack.team``)."""

from django.conf import settings
from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.utils import timezone

from .models import GenericHackathonTeam, GenericHackathonTeamJoin


def capture_enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED", False))


def record_joins(join_model, pairs, at=None):
    """Write one join row per new ``(team_id, user_id)`` pair; existing pairs keep their first time."""
    pairs = sorted({(team_id, user_id) for team_id, user_id in pairs if team_id and user_id})
    if not pairs:
        return
    at = at or timezone.now()
    join_model.objects.bulk_create(
        [join_model(team_id=team_id, user_id=user_id, joined_at=at) for team_id, user_id in pairs],
        ignore_conflicts=True,
    )


def pairs_for(instance, pk_set, reverse):
    """``(team_id, user_id)`` pairs for an ``m2m_changed`` ``post_add`` from either side."""
    if reverse:
        return [(team_id, instance.pk) for team_id in pk_set or ()]
    return [(instance.pk, user_id) for user_id in pk_set or ()]


@receiver(m2m_changed, sender=GenericHackathonTeam.members.through, dispatch_uid="generic_hackathon_team_join")
def team_members_added(sender, instance, action, reverse, pk_set, **kwargs):
    if action != "post_add" or not capture_enabled():
        return
    record_joins(GenericHackathonTeamJoin, pairs_for(instance, pk_set, reverse))
