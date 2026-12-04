import secrets

from django.conf import settings
from django.db import models

# Letters only, without I, L and O, so codes are easy to read out and type.
JOIN_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ"
JOIN_CODE_LENGTH = 6


def new_join_code():
    return "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(JOIN_CODE_LENGTH))


def normalise_join_code(value):
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


class GenericHackathonTeam(models.Model):
    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='generic_teams',
    )
    team_id = models.PositiveIntegerField(blank=True, null=True)
    team_name = models.CharField(max_length=120)
    join_code = models.CharField(
        max_length=12,
        unique=True,
        null=True,
        blank=True,
        editable=False,
        help_text="Random code teammates enter to ask to join.",
    )
    pitch_room = models.ForeignKey(
        'GenericHackathonPitchRoom',
        on_delete=models.SET_NULL,
        related_name='teams',
        null=True,
        blank=True,
    )
    pitch_at = models.DateTimeField(null=True, blank=True)
    pitch_order = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Position in its room's running order, from 1.",
    )
    avatar_url = models.URLField(blank=True, null=True)
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name='generic_hackathon_teams',
        blank=True,
    )
    leader = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='led_generic_hackathon_teams',
        null=True,
        blank=True,
    )
    # FastAPI eval-server credentials, populated by the
    # `approve_teams_for_eval` admin action. Together they form the auth pair
    # participants paste into the WTH submission portal — neither value alone
    # lets a team submit, so both are populated atomically or not at all.
    eval_token = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Plaintext token issued by the eval gateway (stored in teams.token_hash on the cluster).",
    )
    eval_team_uuid = models.UUIDField(
        blank=True,
        null=True,
        unique=True,
        help_text="teams.id UUID from the eval gateway. Participants paste this into the portal Team ID field.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['team_id', 'team_name']
        constraints = [
            models.UniqueConstraint(
                fields=['hackathon', 'team_id'],
                name='unique_generic_hackathon_team_id',
            ),
            models.UniqueConstraint(
                fields=['hackathon', 'team_name'],
                name='unique_generic_hackathon_team_name',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.team_id is None:
            last_team = (
                GenericHackathonTeam.objects
                .filter(hackathon=self.hackathon)
                .order_by('-team_id')
                .first()
            )
            self.team_id = (last_team.team_id + 1) if last_team and last_team.team_id else 1
        if not self.join_code:
            self.join_code = self._unused_join_code()
        super().save(*args, **kwargs)

    @staticmethod
    def _unused_join_code():
        while True:
            code = new_join_code()
            if not GenericHackathonTeam.objects.filter(join_code=code).exists():
                return code

    @property
    def code(self):
        return self.join_code

    def __str__(self):
        return f"{self.team_name} ({self.hackathon.slug})"


class GenericHackathonPitchRoom(models.Model):
    """A Zoom room where teams pitch live. Several run at the same time."""

    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='pitch_rooms',
    )
    name = models.CharField(max_length=80)
    url = models.URLField(max_length=500, help_text="Zoom link teams join.")
    location = models.CharField(
        max_length=20,
        choices=[('sydney', 'Sydney'), ('melbourne', 'Melbourne'), ('virtual', 'Virtual')],
        help_text="Only teams from this location pitch in this room.",
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f"{self.name} ({self.hackathon.slug})"


class GenericHackathonJudgingCriterion(models.Model):
    """Something judges score each pitch on, from 0 to 5, weighted to `points`. Organisers edit these."""

    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='generic_judging_criteria',
    )
    label = models.CharField(max_length=80)
    help = models.CharField(max_length=300, blank=True, help_text="What judges look for.")
    points = models.PositiveSmallIntegerField(default=10, help_text="Maximum points after weighting.")
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f"{self.label} ({self.hackathon.slug})"


class GenericHackathonJudge(models.Model):
    """Someone organisers made a judge. They score the teams pitching in their rooms.

    A judge either has an account (and uses the signed-in Judging tab), or only a name and a
    private judging link, or both. Only a hash of the link's secret is stored.
    """

    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='generic_judges',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='generic_hackathon_judge_roles',
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=120, blank=True, help_text="Shown for judges without an account.")
    rooms = models.ManyToManyField(
        GenericHackathonPitchRoom,
        blank=True,
        related_name='judges',
        help_text="The pitch rooms this judge scores.",
    )
    link_token_hash = models.CharField(max_length=64, blank=True, db_index=True, editable=False)
    link_created_at = models.DateTimeField(null=True, blank=True, editable=False)
    active = models.BooleanField(default=True, help_text="Removed judges keep their scores but can't judge.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['hackathon', 'user'],
                condition=models.Q(user__isnull=False),
                name='generic_judge_unique_per_hackathon',
            ),
        ]

    @property
    def display_name(self):
        if self.name:
            return self.name
        if self.user_id:
            return self.user.full_name or self.user.email
        return f"Judge {self.pk}"

    def __str__(self):
        return f"{self.display_name} judging {self.hackathon.slug}"


class GenericHackathonScore(models.Model):
    """One judge's scores for one team's pitch."""

    team = models.ForeignKey(
        GenericHackathonTeam,
        on_delete=models.CASCADE,
        related_name='judge_scores',
    )
    judge = models.ForeignKey(
        GenericHackathonJudge,
        on_delete=models.CASCADE,
        related_name='scores',
    )
    scores = models.JSONField(default=dict, help_text="Criterion id (as text) to a whole number from 0 to 5.")
    recused = models.BooleanField(default=False, help_text="The judge has a conflict and did not score this team.")
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['team', 'judge'], name='generic_score_one_per_judge_and_team'),
        ]

    def __str__(self):
        return f"{self.judge} scored {self.team}"


class GenericHackathonParticipant(models.Model):
    """Per-person event details, such as where they're taking part from."""

    LOCATION_MELBOURNE = 'melbourne'
    LOCATION_SYDNEY = 'sydney'
    LOCATION_VIRTUAL = 'virtual'
    LOCATION_CHOICES = [
        (LOCATION_MELBOURNE, 'Melbourne'),
        (LOCATION_SYDNEY, 'Sydney'),
        (LOCATION_VIRTUAL, 'Virtual'),
    ]

    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='generic_participants',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='generic_hackathon_participations',
    )
    location = models.CharField(max_length=20, choices=LOCATION_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['hackathon', 'user'],
                name='unique_generic_hackathon_participant',
            ),
        ]

    def __str__(self):
        return f"{self.user} at {self.hackathon.slug}: {self.location}"


class GenericHackathonJoinRequest(models.Model):
    """A pending request to join a team. The leader accepts (-> member) or rejects/cancels (-> row
    deleted), so an existing row always represents a *pending* request."""
    team = models.ForeignKey(
        GenericHackathonTeam,
        on_delete=models.CASCADE,
        related_name='join_requests',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='generic_hackathon_join_requests',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['team', 'user'],
                name='unique_generic_hackathon_join_request',
            ),
        ]

    def __str__(self):
        return f"{self.user} -> {self.team.team_name}"


class GenericHackathonTeamJoin(models.Model):
    """When a member first joined a team (``members`` is a plain M2M with no join date).

    Written by the ``members`` change signal while Auto+ badge capture is on
    (``COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED``). One row per (team, member):
    leaving and rejoining keeps the first time. Read by the ``hack.team`` badge rule.
    """
    team = models.ForeignKey(
        GenericHackathonTeam,
        on_delete=models.CASCADE,
        related_name='join_events',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='generic_hackathon_team_joins',
    )
    joined_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['team', 'user'],
                name='unique_generic_hackathon_team_join',
            ),
        ]
        indexes = [models.Index(fields=['joined_at', 'id'], name='generic_team_join_time_idx')]

    def __str__(self):
        return f"{self.user_id} joined {self.team_id}"


class GenericHackathonSubmission(models.Model):
    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='generic_submissions',
    )
    team = models.ForeignKey(
        GenericHackathonTeam,
        on_delete=models.CASCADE,
        related_name='submissions',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='generic_hackathon_submissions',
    )
    title = models.CharField(max_length=180)
    summary = models.TextField()
    repository_url = models.URLField(blank=True, null=True)
    demo_url = models.URLField(blank=True, null=True)
    slides_url = models.URLField(blank=True, null=True)
    attachment_url = models.URLField(blank=True, null=True)
    attachment_name = models.CharField(max_length=255, blank=True)
    attachment_content_type = models.CharField(max_length=120, blank=True)
    attachment_size = models.PositiveIntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.title} ({self.hackathon.slug})"


class GenericHackathonAnnouncement(models.Model):
    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='generic_announcements',
    )
    title = models.CharField(max_length=255)
    body = models.TextField()
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='generic_hackathon_announcements',
        blank=True,
        null=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.title


class GenericHackathonResource(models.Model):
    hackathon = models.ForeignKey(
        'core.Hackathon',
        on_delete=models.CASCADE,
        related_name='generic_resources',
    )
    title = models.CharField(max_length=180)
    summary = models.TextField()
    body = models.TextField(blank=True)
    url = models.URLField(max_length=500, blank=True, null=True)
    category = models.CharField(max_length=80, blank=True)
    order = models.PositiveIntegerField(default=0)
    release_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Hidden from participants until this time. Leave blank to show it now.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'title']

    def __str__(self):
        return f"{self.title} ({self.hackathon.slug})"


class WattTheHackSettings(models.Model):
    unlocked_scenarios = models.CharField(
        max_length=2000,
        default="t1_welcome,t2_first_code",
        help_text="Comma-separated list of unlocked scenario IDs (e.g. 't1_welcome,t2_first_code,s1_duck_curve')",
    )
    auto_unlock = models.BooleanField(
        default=True,
        help_text="If checked, all scenarios NOT marked as judging will be unlocked automatically.",
    )
    require_team_for_sim = models.BooleanField(
        default=False,
        help_text="If checked, users must be in a WTH team to use the sandbox.",
    )
    
    class Meta:
        verbose_name = "Watt The Hack Settings"
        verbose_name_plural = "Watt The Hack Settings"

    def __str__(self):
        return "Watt The Hack Settings"

    @classmethod
    def get_settings(cls):
        obj, created = cls.objects.get_or_create(id=1)
        return obj
