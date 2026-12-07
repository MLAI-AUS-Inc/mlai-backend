"""Which sidebar section a channel sits in for everyone, when an admin moved it."""

from django.conf import settings
from django.db import models


class ChannelSectionOverride(models.Model):
    """A Chat admin's shared choice of sidebar section for one channel.

    ``channel_key`` is ``relay:<channel uuid>`` for a room everyone shares, or
    ``slack:<workspace>:<conversation>`` for a private Slack channel, which is
    mirrored into a separate room per member and so has no shared room id.
    The override beats every built-in grouping rule in the apps.
    """

    channel_key = models.CharField(max_length=220, unique=True)
    section = models.CharField(max_length=16)
    moved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="community_chat_channel_section_moves",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "channel section override"

    def __str__(self):
        return f"{self.channel_key} -> {self.section}"
