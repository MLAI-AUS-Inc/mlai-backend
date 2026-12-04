from rest_framework import serializers

from core.user_compat import DEFAULT_USER_ROLE
from .models import (
    GenericHackathonAnnouncement,
    GenericHackathonResource,
    GenericHackathonSubmission,
    GenericHackathonTeam,
)


class GenericHackathonMemberSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    email = serializers.EmailField(allow_null=True)
    full_name = serializers.CharField()
    avatar_url = serializers.URLField(allow_null=True, required=False)
    role = serializers.CharField(default=DEFAULT_USER_ROLE)


class GenericHackathonTeamSerializer(serializers.ModelSerializer):
    code = serializers.SerializerMethodField()
    member_count = serializers.SerializerMethodField()
    members = serializers.SerializerMethodField()
    leader_id = serializers.SerializerMethodField()
    # The eval credentials are a pair — both are sensitive (the UUID identifies
    # the team to the eval cluster and, together with the token, lets anyone
    # submit on the team's behalf). Both go through the same member-check, so
    # any future list endpoint that wires up this serializer can't accidentally
    # leak either half. Non-members see `null` for both.
    eval_token = serializers.SerializerMethodField()
    eval_team_uuid = serializers.SerializerMethodField()

    class Meta:
        model = GenericHackathonTeam
        fields = [
            'id',
            'team_id',
            'code',
            'team_name',
            'avatar_url',
            'member_count',
            'members',
            'leader_id',
            'eval_token',
            'eval_team_uuid',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'team_id', 'code', 'member_count', 'members', 'leader_id', 'eval_token', 'eval_team_uuid', 'created_at', 'updated_at']

    def get_code(self, obj):
        # The join code is the only way in, so only teammates and staff see it.
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and user.is_staff:
            return obj.code
        return obj.code if self._requesting_member(obj) else None

    def get_member_count(self, obj):
        return obj.members.count()

    def get_leader_id(self, obj):
        return obj.leader_id

    def _requesting_member(self, obj) -> bool:
        """Whether the request's user belongs to this team."""
        request = self.context.get('request')
        if not (request and request.user and request.user.is_authenticated):
            return False
        return obj.members.filter(id=request.user.id).exists()

    def get_eval_token(self, obj):
        return obj.eval_token if self._requesting_member(obj) else None

    def get_eval_team_uuid(self, obj):
        # UUIDField → str so the JSON wire format is stable. None for non-members.
        if not self._requesting_member(obj):
            return None
        return str(obj.eval_team_uuid) if obj.eval_team_uuid else None

    def _can_see_member_contacts(self, members) -> bool:
        """Member emails are for teammates and staff only, never other participants."""
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return False
        if user.is_staff:
            return True
        return any(member.id == user.id for member in members)

    def get_members(self, obj):
        leader_id = obj.leader_id
        members = list(obj.members.all())
        show_contacts = self._can_see_member_contacts(members)
        return [
            {
                'id': member.id,
                'email': member.email if show_contacts else None,
                'full_name': member.full_name,
                'avatar_url': member.avatar_url,
                'role': 'leader' if member.id == leader_id else DEFAULT_USER_ROLE,
            }
            for member in members
        ]


class GenericHackathonSubmissionSerializer(serializers.ModelSerializer):
    team = GenericHackathonTeamSerializer(read_only=True)
    submitted_by = serializers.SerializerMethodField()
    submitted_at = serializers.DateTimeField(source='created_at', read_only=True)

    class Meta:
        model = GenericHackathonSubmission
        fields = [
            'id',
            'title',
            'summary',
            'repository_url',
            'demo_url',
            'slides_url',
            'attachment_url',
            'attachment_name',
            'attachment_content_type',
            'attachment_size',
            'team',
            'submitted_by',
            'submitted_at',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'attachment_url',
            'attachment_name',
            'attachment_content_type',
            'attachment_size',
            'team',
            'submitted_by',
            'submitted_at',
            'created_at',
            'updated_at',
        ]

    def get_submitted_by(self, obj):
        return {
            'id': obj.user_id,
            'email': obj.user.email,
            'full_name': obj.user.full_name,
            'avatar_url': obj.user.avatar_url,
        }


class GenericHackathonAnnouncementSerializer(serializers.ModelSerializer):
    author = serializers.SerializerMethodField()
    date = serializers.SerializerMethodField()
    datetime = serializers.DateTimeField(source='created_at', read_only=True)

    class Meta:
        model = GenericHackathonAnnouncement
        fields = ['id', 'title', 'body', 'date', 'datetime', 'author']

    def get_author(self, obj):
        if obj.author is None:
            return {
                'name': 'MLAI',
                'imageUrl': 'https://ui-avatars.com/api/?name=MLAI',
                'href': '/',
            }
        return {
            'name': obj.author.full_name or obj.author.email,
            'imageUrl': obj.author.avatar_url or f"https://ui-avatars.com/api/?name={obj.author.full_name or obj.author.email}",
            'href': f"/users/{obj.author_id}",
        }

    def get_date(self, obj):
        return obj.created_at.strftime("%Y-%m-%d %H:%M")


class GenericHackathonResourceSerializer(serializers.ModelSerializer):
    class Meta:
        model = GenericHackathonResource
        fields = [
            'id',
            'title',
            'summary',
            'body',
            'url',
            'category',
            'order',
            'release_at',
        ]
