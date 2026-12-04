"""Record when members join Health Hack teams (Auto+ badge capture, ``hack.team``)."""

from django.conf import settings
from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.utils import timezone

from .models import Team, TeamJoin


@receiver(m2m_changed, sender=Team.members.through, dispatch_uid="hospital_team_join")
def team_members_added(sender, instance, action, reverse, pk_set, **kwargs):
    """One join row per new (team, member) pair while ``COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED`` is on."""
    if action != "post_add" or not getattr(settings, "COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED", False):
        return
    if reverse:
        pairs = {(team_id, instance.pk) for team_id in pk_set or ()}
    else:
        pairs = {(instance.pk, user_id) for user_id in pk_set or ()}
    if not pairs:
        return
    at = timezone.now()
    TeamJoin.objects.bulk_create(
        [TeamJoin(team_id=team_id, user_id=user_id, joined_at=at) for team_id, user_id in sorted(pairs)],
        ignore_conflicts=True,
    )
