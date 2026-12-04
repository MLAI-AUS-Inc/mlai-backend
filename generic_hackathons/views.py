import os
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from core.models import Hackathon
from core.permissions import HasAPIKey, HasRooApiKey
from core.slack_users import (
    resolve_existing_user,
    resolve_or_create_user,
    validate_slack_id,
)
from .models import (
    GenericHackathonAnnouncement,
    GenericHackathonJoinRequest,
    GenericHackathonJudge,
    GenericHackathonJudgingCriterion,
    GenericHackathonParticipant,
    GenericHackathonPitchRoom,
    GenericHackathonResource,
    GenericHackathonScore,
    GenericHackathonSubmission,
    GenericHackathonTeam,
    normalise_join_code,
)
from .serializers import (
    GenericHackathonAnnouncementSerializer,
    GenericHackathonResourceSerializer,
    GenericHackathonSubmissionSerializer,
    GenericHackathonTeamSerializer,
)


GENERIC_HACKATHON_MAX_TEAM_MEMBERS = 6
GENERIC_HACKATHON_MIN_TEAM_MEMBERS = 2
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
ALLOWED_ATTACHMENT_CONTENT_TYPES = {
    'application/pdf',
    'application/zip',
    'application/x-zip-compressed',
    'application/vnd.ms-powerpoint',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/msword',
    'text/plain',
    'text/csv',
    'image/jpeg',
    'image/png',
    'image/webp',
    'video/mp4',
}


def _get_hackathon(slug):
    return get_object_or_404(Hackathon, slug=slug)


def _current_team(user, hackathon):
    return (
        GenericHackathonTeam.objects
        .filter(hackathon=hackathon, members=user)
        .prefetch_related('members')
        .first()
    )


def _switch_user_to_team(user, hackathon, team):
    for existing_team in GenericHackathonTeam.objects.filter(hackathon=hackathon, members=user):
        if existing_team.id != team.id:
            existing_team.members.remove(user)
    team.members.add(user)
    # The creator of a team (its first member) becomes its leader; this also re-seeds a leader for
    # a team that was left leaderless (e.g. after a disband).
    if team.leader_id is None:
        team.leader = user
        team.save(update_fields=['leader'])


def _validate_attachment(file_obj):
    if file_obj.size > MAX_ATTACHMENT_BYTES:
        return f"Attachment must be {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB or smaller."

    content_type = getattr(file_obj, 'content_type', '') or ''
    if content_type and content_type not in ALLOWED_ATTACHMENT_CONTENT_TYPES:
        return "Attachment type is not supported."

    return None


def _upload_attachment(file_obj, hackathon_slug, user_id):
    from core.firebase_utils import upload_file_to_storage

    _, ext = os.path.splitext(file_obj.name or '')
    safe_ext = ext.lower()[:20]
    destination = f"generic-hackathons/{hackathon_slug}/submissions/{user_id}/{uuid4()}{safe_ext}"
    return upload_file_to_storage(
        file_obj,
        destination,
        content_type=getattr(file_obj, 'content_type', None),
    )


class GenericHackathonTeamListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        teams = (
            GenericHackathonTeam.objects
            .filter(hackathon=hackathon)
            .prefetch_related('members')
            .order_by('team_id')
        )
        serializer = GenericHackathonTeamSerializer(teams, many=True, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        team_name = (request.data.get('team_name') or request.data.get('name') or '').strip()
        avatar_url = request.data.get('avatar_url') or None

        if not team_name:
            return Response({'error': 'team_name is required'}, status=status.HTTP_400_BAD_REQUEST)

        existing = GenericHackathonTeam.objects.filter(
            hackathon=hackathon,
            team_name__iexact=team_name,
        ).first()
        if existing is not None:
            # You can only "create" a team you already belong to (idempotent save). Otherwise the
            # name is taken and you must REQUEST to join -- creating must not be an instant-join
            # backdoor around the approval flow.
            if existing.members.filter(id=request.user.id).exists():
                if avatar_url and not existing.avatar_url:
                    existing.avatar_url = avatar_url
                    existing.save(update_fields=['avatar_url'])
                return Response(
                    {'created': False, 'team': GenericHackathonTeamSerializer(existing, context={'request': request}).data},
                    status=status.HTTP_200_OK,
                )
            return Response(
                {'error': f'A team named "{existing.team_name}" already exists. Search for it to request to join.'},
                status=status.HTTP_409_CONFLICT,
            )

        if _current_team(request.user, hackathon) is not None:
            return Response(
                {'error': 'Leave your current team before creating a new one.'},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            team = GenericHackathonTeam.objects.create(
                hackathon=hackathon,
                team_name=team_name,
                avatar_url=avatar_url,
            )
        except IntegrityError:
            return Response({'error': 'Team already exists.'}, status=status.HTTP_409_CONFLICT)

        _switch_user_to_team(request.user, hackathon, team)
        return Response(
            {'created': True, 'team': GenericHackathonTeamSerializer(team, context={'request': request}).data},
            status=status.HTTP_201_CREATED,
        )


class GenericHackathonCurrentTeamView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        team = _current_team(request.user, hackathon)
        if team is None:
            return Response(None, status=status.HTTP_200_OK)
        return Response(GenericHackathonTeamSerializer(team, context={'request': request}).data, status=status.HTTP_200_OK)


class GenericHackathonJoinTeamView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        team_id = request.data.get('team_id')
        code = request.data.get('code')
        team = None

        if team_id is not None:
            team = GenericHackathonTeam.objects.filter(hackathon=hackathon, team_id=team_id).first()
        elif code:
            join_code = normalise_join_code(code)
            if join_code:
                team = GenericHackathonTeam.objects.filter(hackathon=hackathon, join_code=join_code).first()
            if team is None:
                team = GenericHackathonTeam.objects.filter(
                    hackathon=hackathon,
                    team_name__iexact=str(code).strip(),
                ).first()
        else:
            return Response({'error': 'team_id or code is required'}, status=status.HTTP_400_BAD_REQUEST)

        if team is None:
            return Response({'error': 'Team not found.'}, status=status.HTTP_404_NOT_FOUND)

        if team.members.filter(id=request.user.id).exists():
            return Response({'error': "You're already on this team."}, status=status.HTTP_400_BAD_REQUEST)

        # Must leave first: no requesting elsewhere while active on a team (prevents stream-hopping).
        if _current_team(request.user, hackathon) is not None:
            return Response(
                {'error': 'Leave your current team before requesting to join another.'},
                status=status.HTTP_409_CONFLICT,
            )

        if team.members.count() >= GENERIC_HACKATHON_MAX_TEAM_MEMBERS:
            return Response(
                {'error': 'Team is full.', 'max_members': GENERIC_HACKATHON_MAX_TEAM_MEMBERS},
                status=status.HTTP_409_CONFLICT,
            )

        join_request, created = GenericHackathonJoinRequest.objects.get_or_create(team=team, user=request.user)
        return Response(
            {
                'pending': True,
                'request_id': join_request.id,
                'team_id': team.team_id,
                'team_name': team.team_name,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class GenericHackathonLeaveTeamView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        team = _current_team(request.user, hackathon)
        if team is None:
            return Response({'error': 'You are not on a team.'}, status=status.HTTP_400_BAD_REQUEST)

        member_count = team.members.count()
        # Per design: the leader must hand off (or disband) before leaving a populated team.
        if team.leader_id == request.user.id and member_count > 1:
            return Response(
                {'error': 'Transfer leadership to a teammate before leaving, or disband the team.'},
                status=status.HTTP_409_CONFLICT,
            )
        # Min-2 guard: don't let a leave drop the team below the playable size.
        if member_count <= GENERIC_HACKATHON_MIN_TEAM_MEMBERS:
            return Response(
                {
                    'error': (
                        f'Your team needs at least {GENERIC_HACKATHON_MIN_TEAM_MEMBERS} members — '
                        'leaving would drop it below that. Ask the leader to disband instead.'
                    ),
                    'min_members': GENERIC_HACKATHON_MIN_TEAM_MEMBERS,
                },
                status=status.HTTP_409_CONFLICT,
            )

        team.members.remove(request.user)
        return Response({'left': True}, status=status.HTTP_200_OK)


class GenericHackathonTransferLeadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        team = _current_team(request.user, hackathon)
        if team is None:
            return Response({'error': 'You are not on a team.'}, status=status.HTTP_400_BAD_REQUEST)
        if team.leader_id != request.user.id:
            return Response(
                {'error': 'Only the team leader can transfer leadership.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            new_leader_id = int(request.data.get('member_id') or request.data.get('user_id') or 0)
        except (TypeError, ValueError):
            new_leader_id = 0
        if not new_leader_id:
            return Response({'error': 'member_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if new_leader_id == request.user.id:
            return Response({'error': 'You are already the leader.'}, status=status.HTTP_400_BAD_REQUEST)

        new_leader = team.members.filter(id=new_leader_id).first()
        if new_leader is None:
            return Response({'error': 'That user is not on your team.'}, status=status.HTTP_400_BAD_REQUEST)

        team.leader = new_leader
        team.save(update_fields=['leader'])
        return Response(GenericHackathonTeamSerializer(team, context={'request': request}).data, status=status.HTTP_200_OK)


class GenericHackathonDisbandTeamView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        team = _current_team(request.user, hackathon)
        if team is None:
            return Response({'error': 'You are not on a team.'}, status=status.HTTP_400_BAD_REQUEST)
        if team.leader_id != request.user.id:
            return Response(
                {'error': 'Only the team leader can disband the team.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Empty the team (frees every member) but keep the record so FK'd submissions survive.
        team.members.clear()
        team.leader = None
        team.save(update_fields=['leader'])
        return Response({'disbanded': True}, status=status.HTTP_200_OK)


def _serialize_join_request(req):
    user = req.user
    return {
        'id': req.id,
        'user': {
            'id': user.id,
            'full_name': user.full_name,
            'email': user.email,
            'avatar_url': user.avatar_url,
        },
        'team_id': req.team.team_id,
        'team_name': req.team.team_name,
        'created_at': req.created_at.isoformat(),
    }


class GenericHackathonJoinRequestsView(APIView):
    """`incoming` = requests to the team you lead; `outgoing` = your own pending requests."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        led_team = GenericHackathonTeam.objects.filter(hackathon=hackathon, leader=request.user).first()
        incoming = []
        if led_team is not None:
            incoming = [
                _serialize_join_request(req)
                for req in led_team.join_requests.select_related('user', 'team').all()
            ]
        outgoing = [
            _serialize_join_request(req)
            for req in (
                GenericHackathonJoinRequest.objects
                .filter(user=request.user, team__hackathon=hackathon)
                .select_related('user', 'team')
            )
        ]
        return Response({'incoming': incoming, 'outgoing': outgoing}, status=status.HTTP_200_OK)


class GenericHackathonAcceptRequestView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug, request_id):
        hackathon = _get_hackathon(slug)
        join_request = (
            GenericHackathonJoinRequest.objects
            .filter(id=request_id, team__hackathon=hackathon)
            .select_related('team', 'user')
            .first()
        )
        if join_request is None:
            return Response({'error': 'Request not found.'}, status=status.HTTP_404_NOT_FOUND)

        team = join_request.team
        if team.leader_id != request.user.id:
            return Response(
                {'error': 'Only the team leader can accept join requests.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        applicant = join_request.user
        if team.members.filter(id=applicant.id).exists():
            join_request.delete()
            return Response(GenericHackathonTeamSerializer(team, context={'request': request}).data, status=status.HTTP_200_OK)
        if _current_team(applicant, hackathon) is not None:
            join_request.delete()
            return Response(
                {'error': 'That person already joined another team.'},
                status=status.HTTP_409_CONFLICT,
            )
        if team.members.count() >= GENERIC_HACKATHON_MAX_TEAM_MEMBERS:
            return Response(
                {'error': 'Team is full.', 'max_members': GENERIC_HACKATHON_MAX_TEAM_MEMBERS},
                status=status.HTTP_409_CONFLICT,
            )

        team.members.add(applicant)
        # The applicant now has a team -- clear every pending request they have in this hackathon.
        GenericHackathonJoinRequest.objects.filter(user=applicant, team__hackathon=hackathon).delete()
        return Response(GenericHackathonTeamSerializer(team, context={'request': request}).data, status=status.HTTP_200_OK)


class GenericHackathonRejectRequestView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug, request_id):
        hackathon = _get_hackathon(slug)
        join_request = (
            GenericHackathonJoinRequest.objects
            .filter(id=request_id, team__hackathon=hackathon)
            .select_related('team')
            .first()
        )
        if join_request is None:
            return Response({'error': 'Request not found.'}, status=status.HTTP_404_NOT_FOUND)
        if join_request.team.leader_id != request.user.id:
            return Response(
                {'error': 'Only the team leader can reject join requests.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        join_request.delete()
        return Response({'rejected': True}, status=status.HTTP_200_OK)


class GenericHackathonCancelRequestView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug, request_id):
        hackathon = _get_hackathon(slug)
        deleted, _ = (
            GenericHackathonJoinRequest.objects
            .filter(id=request_id, team__hackathon=hackathon, user=request.user)
            .delete()
        )
        if not deleted:
            return Response({'error': 'Request not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response({'cancelled': True}, status=status.HTTP_200_OK)


class GenericHackathonSubmissionListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        team = _current_team(request.user, hackathon)
        if team is None:
            return Response([], status=status.HTTP_200_OK)
        submissions = (
            GenericHackathonSubmission.objects
            .filter(hackathon=hackathon, team=team)
            .select_related('team', 'user')
            .prefetch_related('team__members')
        )
        return Response(
            GenericHackathonSubmissionSerializer(submissions, many=True, context={'request': request}).data,
            status=status.HTTP_200_OK,
        )

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        if hackathon.submissions_closed() and not request.user.is_staff:
            return Response(
                {'error': 'Submissions are closed.', 'submission_deadline': hackathon.submission_deadline},
                status=status.HTTP_403_FORBIDDEN,
            )
        team = _current_team(request.user, hackathon)
        if team is None:
            return Response(
                {'error': 'You must join or create a team before submitting.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        title = (request.data.get('title') or '').strip()
        summary = (request.data.get('summary') or '').strip()
        if not title:
            return Response({'error': 'title is required'}, status=status.HTTP_400_BAD_REQUEST)
        if not summary:
            return Response({'error': 'summary is required'}, status=status.HTTP_400_BAD_REQUEST)

        attachment_file = request.FILES.get('attachment')
        attachment_data = {}
        if attachment_file:
            validation_error = _validate_attachment(attachment_file)
            if validation_error:
                return Response({'error': validation_error}, status=status.HTTP_400_BAD_REQUEST)
            attachment_data = {
                'attachment_url': _upload_attachment(attachment_file, hackathon.slug, request.user.id),
                'attachment_name': attachment_file.name or '',
                'attachment_content_type': getattr(attachment_file, 'content_type', '') or '',
                'attachment_size': attachment_file.size,
            }

        submission = GenericHackathonSubmission.objects.create(
            hackathon=hackathon,
            team=team,
            user=request.user,
            title=title,
            summary=summary,
            repository_url=request.data.get('repository_url') or None,
            demo_url=request.data.get('demo_url') or None,
            slides_url=request.data.get('slides_url') or None,
            **attachment_data,
        )

        return Response(
            GenericHackathonSubmissionSerializer(submission, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


class GenericHackathonSubmissionDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug, submission_id):
        hackathon = _get_hackathon(slug)
        team = _current_team(request.user, hackathon)
        if team is None:
            return Response({'error': 'Team not found.'}, status=status.HTTP_404_NOT_FOUND)
        submission = get_object_or_404(
            GenericHackathonSubmission.objects.select_related('team', 'user').prefetch_related('team__members'),
            id=submission_id,
            hackathon=hackathon,
            team=team,
        )
        return Response(GenericHackathonSubmissionSerializer(submission, context={'request': request}).data, status=status.HTTP_200_OK)


class GenericHackathonAnnouncementListView(APIView):
    """Announcements for a generic hackathon.

    GET  — participant-facing list (session/JWT auth).
    POST — create an announcement via the Roo bot. Authenticated with the Roo
           API key, and additionally gated so that only the requesting Slack
           user who maps to a Django **superuser** may publish.
    """
    throttle_classes = [AnonRateThrottle]

    def get_permissions(self):
        if self.request.method == 'POST':
            return [(HasAPIKey | HasRooApiKey)()]
        return [permissions.IsAuthenticated()]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        announcements = (
            GenericHackathonAnnouncement.objects
            .filter(hackathon=hackathon)
            .select_related('author')
        )
        return Response(
            GenericHackathonAnnouncementSerializer(announcements, many=True).data,
            status=status.HTTP_200_OK,
        )

    def post(self, request, slug):
        """Create an announcement on behalf of a Slack superuser (Roo bot).

        Payload:
            title, body          — announcement content (required)
            requester_slack_id   — Slack ID of the human who triggered it; must
                                   resolve to a Django superuser (authorisation)
            slack_user_id        — optional Slack ID to attribute as the author
                                   (Roo's bot id); falls back to a generic
                                   "MLAI" author when absent/unresolvable
        """
        hackathon = _get_hackathon(slug)

        title = (request.data.get('title') or '').strip()
        body = (request.data.get('body') or '').strip()
        if not title or not body:
            return Response(
                {'detail': 'title and body are required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        requester_slack_id = request.data.get('requester_slack_id')
        is_valid, error_msg = validate_slack_id(requester_slack_id)
        if not is_valid:
            return Response(
                {'detail': f'requester_slack_id is invalid: {error_msg}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        requester = resolve_existing_user(requester_slack_id)
        if requester is None or not requester.is_superuser:
            return Response(
                {'detail': 'Only MLAI superusers can create announcements.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Attribute authorship to the Roo bot identity when supplied; otherwise
        # the serializer renders a generic "MLAI" author.
        author = None
        author_slack_id = request.data.get('slack_user_id')
        if author_slack_id:
            author_valid, _ = validate_slack_id(author_slack_id)
            if author_valid:
                author = resolve_or_create_user(author_slack_id)

        announcement = GenericHackathonAnnouncement.objects.create(
            hackathon=hackathon,
            title=title,
            body=body,
            author=author,
        )

        return Response(
            GenericHackathonAnnouncementSerializer(announcement).data,
            status=status.HTTP_201_CREATED,
        )


def release_resources_now(queryset):
    """Release sealed resources immediately. Already-released ones keep their time."""
    now = timezone.now()
    return queryset.filter(release_at__gt=now).update(release_at=now)


def _hackathon_detail(hackathon):
    return {
        'name': hackathon.name,
        'slug': hackathon.slug,
        'start_date': hackathon.start_date,
        'end_date': hackathon.end_date,
        'submission_deadline': hackathon.submission_deadline,
        'submissions_closed': hackathon.submissions_closed(),
    }


class GenericHackathonDetailView(APIView):
    """Event details the signed-in app needs, such as the submission deadline.

    Staff can move the deadline with PATCH {"submission_deadline": ISO-8601 or null}.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        return Response(_hackathon_detail(_get_hackathon(slug)), status=status.HTTP_200_OK)

    def patch(self, request, slug):
        if not request.user.is_staff:
            return Response({'error': 'Only organisers can change the deadline.'}, status=status.HTTP_403_FORBIDDEN)
        if 'submission_deadline' not in request.data:
            return Response({'error': 'Send "submission_deadline".'}, status=status.HTTP_400_BAD_REQUEST)
        hackathon = _get_hackathon(slug)
        raw = request.data.get('submission_deadline')
        if raw in (None, ''):
            deadline = None
        else:
            deadline = parse_datetime(str(raw))
            if deadline is None or timezone.is_naive(deadline):
                return Response(
                    {'error': 'Send the deadline as an ISO 8601 time with a timezone.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        hackathon.submission_deadline = deadline
        hackathon.save(update_fields=['submission_deadline', 'updated_at'])
        return Response(_hackathon_detail(hackathon), status=status.HTTP_200_OK)


class GenericHackathonParticipantView(APIView):
    """The signed-in person's own event details: where they're taking part from."""

    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def _payload(participant, hackathon=None, user=None):
        payload = {'location': participant.location if participant else None}
        if hackathon is not None and user is not None:
            payload['is_judge'] = GenericHackathonJudge.objects.filter(hackathon=hackathon, user=user, active=True).exists()
        return payload

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        participant = GenericHackathonParticipant.objects.filter(hackathon=hackathon, user=request.user).first()
        return Response(self._payload(participant, hackathon, request.user), status=status.HTTP_200_OK)

    def put(self, request, slug):
        hackathon = _get_hackathon(slug)
        location = str(request.data.get('location') or '').strip().lower()
        valid = dict(GenericHackathonParticipant.LOCATION_CHOICES)
        if location not in valid:
            return Response(
                {'error': 'Choose Melbourne, Sydney or Virtual.', 'choices': list(valid)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        participant, _ = GenericHackathonParticipant.objects.update_or_create(
            hackathon=hackathon,
            user=request.user,
            defaults={'location': location},
        )
        return Response(self._payload(participant, hackathon, request.user), status=status.HTTP_200_OK)


class GenericHackathonStaffTeamsView(APIView):
    """Every registered team with codes, members, emails and locations (staff only)."""

    permission_classes = [permissions.IsAdminUser]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        locations = dict(
            GenericHackathonParticipant.objects
            .filter(hackathon=hackathon)
            .values_list('user_id', 'location')
        )
        teams = (
            GenericHackathonTeam.objects
            .filter(hackathon=hackathon)
            .select_related('pitch_room')
            .prefetch_related('members')
            .order_by('team_id')
        )
        team_rows = []
        on_a_team = set()
        for team in teams:
            members = sorted(team.members.all(), key=lambda m: (m.id != team.leader_id, (m.full_name or m.email or '').lower()))
            on_a_team.update(m.id for m in members)
            team_rows.append({
                'id': team.id,
                'team_name': team.team_name,
                'code': team.code,
                'created_at': team.created_at,
                'member_count': len(members),
                'pending_requests': team.join_requests.count(),
                'pitch': _staff_pitch(team),
                'members': [
                    {
                        'id': m.id,
                        'full_name': m.full_name,
                        'email': m.email,
                        'role': 'leader' if m.id == team.leader_id else 'member',
                        'location': locations.get(m.id),
                    }
                    for m in members
                ],
            })
        counts = {key: 0 for key, _ in GenericHackathonParticipant.LOCATION_CHOICES}
        for location in locations.values():
            counts[location] = counts.get(location, 0) + 1
        return Response(
            {
                'teams': team_rows,
                'participants': {
                    'with_location': len(locations),
                    'by_location': counts,
                    'without_team': len(set(locations) - on_a_team),
                },
            },
            status=status.HTTP_200_OK,
        )


class GenericHackathonResourceReleaseView(APIView):
    """Organisers release sealed briefs early from the website (staff only)."""

    permission_classes = [permissions.IsAdminUser]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        resources = GenericHackathonResource.objects.filter(hackathon=hackathon)
        ids = request.data.get('ids')
        if request.data.get('all') is not True:
            if not isinstance(ids, list) or not ids or not all(isinstance(i, int) for i in ids):
                return Response(
                    {'error': 'Send "ids" (a list of resource ids) or "all": true.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            resources = resources.filter(id__in=ids)
        released = release_resources_now(resources)
        return Response({'released': released}, status=status.HTTP_200_OK)


class GenericHackathonResourceListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        resources = GenericHackathonResource.objects.filter(hackathon=hackathon)
        if not request.user.is_staff:
            # Unreleased resources are withheld entirely, so titles and links don't leak early.
            resources = resources.filter(
                Q(release_at__isnull=True) | Q(release_at__lte=timezone.now())
            )
        return Response(
            GenericHackathonResourceSerializer(resources, many=True).data,
            status=status.HTTP_200_OK,
        )


class KindnessCreditsView(APIView):
    """Membership is checked again on every API request, including direct access."""

    permission_classes = [permissions.IsAuthenticated]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex, nofollow"
        response["Referrer-Policy"] = "no-referrer"
        return response

    def get(self, request, slug):
        if slug != "kindness":
            return Response({"error": "Not found."}, status=404)
        hackathon = _get_hackathon(slug)
        # _current_team queries actual members. Pending requests and event
        # registrations do not enter this relationship. Staff get no bypass.
        if _current_team(request.user, hackathon) is None:
            return Response({"error": "An approved team membership is required."}, status=403)
        from .credits import configured_credits
        content = configured_credits()
        if content is None:
            return Response({"error": "Credits are not available yet."}, status=503)
        return Response(content)


# Live pitches ---------------------------------------------------------------

MAX_PITCH_ROOMS = 12


def _staff_pitch(team):
    if team.pitch_room_id is None:
        return None
    return {
        'room_id': team.pitch_room_id,
        'room_name': team.pitch_room.name,
        'pitch_at': team.pitch_at,
        'order': team.pitch_order,
    }


def _team_locations(hackathon, teams):
    """Each team's pitch location: where most of its members said they are."""
    from .pitches import team_location

    by_user = dict(
        GenericHackathonParticipant.objects.filter(hackathon=hackathon).values_list('user_id', 'location')
    )
    return {team.id: team_location(by_user.get(member.id) for member in team.members.all()) for team in teams}


def _no_store(response):
    response['Cache-Control'] = 'private, no-store'
    return response


class GenericHackathonTeamPitchView(APIView):
    """A team's own pitch room, Zoom link and time, once organisers publish the schedule."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        team = _current_team(request.user, hackathon)
        if team is None:
            return _no_store(Response({'error': 'Join a team first.'}, status=status.HTTP_404_NOT_FOUND))
        room = team.pitch_room
        if not hackathon.pitch_schedule_published or room is None or team.pitch_at is None:
            return _no_store(Response({'published': False}, status=status.HTTP_200_OK))
        return _no_store(Response(
            {
                'published': True,
                'room': {'name': room.name, 'url': room.url},
                'pitch_at': team.pitch_at,
                'order': team.pitch_order,
                'room_size': room.teams.count(),
                'minutes': hackathon.pitch_minutes,
            },
            status=status.HTTP_200_OK,
        ))


class GenericHackathonStaffPitchesView(APIView):
    """The whole running order for organisers, including unscheduled teams."""

    permission_classes = [permissions.IsAdminUser]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        rooms = GenericHackathonPitchRoom.objects.filter(hackathon=hackathon)
        teams = (
            GenericHackathonTeam.objects
            .filter(hackathon=hackathon, members__isnull=False)
            .distinct()
            .select_related('pitch_room')
            .prefetch_related('members')
            .order_by('pitch_at', 'pitch_order', 'team_name')
        )
        teams = list(teams)
        locations = _team_locations(hackathon, teams)
        return _no_store(Response(
            {
                'published': hackathon.pitch_schedule_published,
                'minutes': hackathon.pitch_minutes,
                'rooms': [{'id': r.id, 'name': r.name, 'url': r.url, 'location': r.location} for r in rooms],
                'teams': [
                    {
                        'id': team.id,
                        'team_name': team.team_name,
                        'member_count': len(team.members.all()),
                        'members': [
                            {'id': m.id, 'full_name': m.full_name or m.email, 'leader': m.id == team.leader_id}
                            for m in sorted(team.members.all(), key=lambda m: (m.id != team.leader_id, m.id))
                        ],
                        'location': locations[team.id],
                        'pitch': _staff_pitch(team),
                    }
                    for team in teams
                ],
            },
            status=status.HTTP_200_OK,
        ))


def _https_url(value):
    from urllib.parse import urlsplit

    text = str(value or '').strip()
    if len(text) > 500:
        return None
    parts = urlsplit(text)
    if parts.scheme != 'https' or not parts.hostname or '.' not in parts.hostname or parts.username or parts.password:
        return None
    return text


class GenericHackathonStaffPitchRoomsView(APIView):
    """Replace the list of pitch rooms. Teams in a removed room lose their slot."""

    permission_classes = [permissions.IsAdminUser]

    def put(self, request, slug):
        hackathon = _get_hackathon(slug)
        rows = request.data.get('rooms')
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_PITCH_ROOMS:
            return Response(
                {'error': f'Send between 1 and {MAX_PITCH_ROOMS} rooms.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        cleaned = []
        for index, row in enumerate(rows, start=1):
            row = row if isinstance(row, dict) else {}
            name = str(row.get('name') or '').strip()[:80]
            url = _https_url(row.get('url'))
            if not name or not url:
                return Response(
                    {'error': f'Room {index} needs a name and an https:// Zoom link.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            location = str(row.get('location') or '').strip().lower()
            if location not in ('sydney', 'melbourne', 'virtual'):
                return Response(
                    {'error': f'Choose Sydney, Melbourne or Virtual for room {index}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            room_id = row.get('id')
            cleaned.append((room_id if isinstance(room_id, int) else None, name, url, location))

        with transaction.atomic():
            existing = {room.id: room for room in GenericHackathonPitchRoom.objects.filter(hackathon=hackathon)}
            kept = set()
            for order, (room_id, name, url, location) in enumerate(cleaned):
                room = existing.get(room_id)
                if room is None:
                    room = GenericHackathonPitchRoom(hackathon=hackathon)
                room.name, room.url, room.order, room.location = name, url, order, location
                room.save()
                kept.add(room.id)
            removed = [room_id for room_id in existing if room_id not in kept]
            if removed:
                GenericHackathonTeam.objects.filter(pitch_room_id__in=removed).update(
                    pitch_room=None, pitch_at=None, pitch_order=None,
                )
                GenericHackathonPitchRoom.objects.filter(id__in=removed).delete()
        return GenericHackathonStaffPitchesView().get(request, slug)


class GenericHackathonStaffPitchScheduleView(APIView):
    """Shuffle every team across the rooms. Always hides the schedule until re-published."""

    permission_classes = [permissions.IsAdminUser]

    def post(self, request, slug):
        from .pitches import build_schedule

        hackathon = _get_hackathon(slug)
        start_at = parse_datetime(str(request.data.get('start_at') or ''))
        if start_at is None or timezone.is_naive(start_at):
            return Response(
                {'error': 'Send the first pitch time as an ISO 8601 time with a timezone.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            minutes = int(request.data.get('minutes_per_team'))
        except (TypeError, ValueError):
            minutes = 0
        if not 1 <= minutes <= 60:
            return Response({'error': 'Minutes per team must be 1 to 60.'}, status=status.HTTP_400_BAD_REQUEST)
        rooms = list(GenericHackathonPitchRoom.objects.filter(hackathon=hackathon))
        if not rooms:
            return Response({'error': 'Add at least one room first.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            # Disbanded (empty) teams don't pitch; they also lose any old slot.
            GenericHackathonTeam.objects.filter(hackathon=hackathon, members__isnull=True).update(
                pitch_room=None, pitch_at=None, pitch_order=None,
            )
            team_ids = (
                GenericHackathonTeam.objects
                .filter(hackathon=hackathon, members__isnull=False)
                .values_list('id', flat=True)
                .distinct()
            )
            teams = list(GenericHackathonTeam.objects.select_for_update().filter(id__in=list(team_ids)))
            locations = _team_locations(hackathon, teams)
            try:
                schedule = build_schedule(
                    teams, rooms, start_at, minutes,
                    location_of_team=lambda team: locations[team.id],
                    location_of_room=lambda room: room.location,
                )
            except ValueError as error:
                transaction.set_rollback(True)
                return Response({'error': str(error)}, status=status.HTTP_400_BAD_REQUEST)
            for team, room, pitch_at, order in schedule:
                team.pitch_room, team.pitch_at, team.pitch_order = room, pitch_at, order
                team.save(update_fields=['pitch_room', 'pitch_at', 'pitch_order'])
            hackathon.pitch_schedule_published = False
            hackathon.pitch_minutes = minutes
            hackathon.save(update_fields=['pitch_schedule_published', 'pitch_minutes', 'updated_at'])
        return GenericHackathonStaffPitchesView().get(request, slug)


class GenericHackathonStaffTeamPitchView(APIView):
    """Move one team to a room and time, or clear its slot with room_id null."""

    permission_classes = [permissions.IsAdminUser]

    def patch(self, request, slug, team_pk):
        from .pitches import renumber_room

        hackathon = _get_hackathon(slug)
        team = get_object_or_404(GenericHackathonTeam, hackathon=hackathon, pk=team_pk)
        old_room = team.pitch_room
        room_id = request.data.get('room_id')
        if room_id in (None, ''):
            team.pitch_room, team.pitch_at, team.pitch_order = None, None, None
        else:
            room = GenericHackathonPitchRoom.objects.filter(hackathon=hackathon, pk=room_id).first()
            pitch_at = parse_datetime(str(request.data.get('pitch_at') or ''))
            if room is None:
                return Response({'error': 'Room not found.'}, status=status.HTTP_400_BAD_REQUEST)
            if pitch_at is None or timezone.is_naive(pitch_at):
                return Response(
                    {'error': 'Send the pitch time as an ISO 8601 time with a timezone.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            team.pitch_room, team.pitch_at = room, pitch_at
        with transaction.atomic():
            team.save(update_fields=['pitch_room', 'pitch_at', 'pitch_order'])
            for room in {old_room, team.pitch_room} - {None}:
                renumber_room(room)
        return GenericHackathonStaffPitchesView().get(request, slug)


class GenericHackathonStaffPitchPublishView(APIView):
    """Show or hide the schedule (rooms, links, times) from teams."""

    permission_classes = [permissions.IsAdminUser]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        published = request.data.get('published')
        if not isinstance(published, bool):
            return Response({'error': 'Send "published": true or false.'}, status=status.HTTP_400_BAD_REQUEST)
        if published and not GenericHackathonTeam.objects.filter(hackathon=hackathon, pitch_room__isnull=False).exists():
            return Response({'error': 'Make the schedule before publishing it.'}, status=status.HTTP_400_BAD_REQUEST)
        hackathon.pitch_schedule_published = published
        hackathon.save(update_fields=['pitch_schedule_published', 'updated_at'])
        return GenericHackathonStaffPitchesView().get(request, slug)


# Organiser team editing ------------------------------------------------------


def _staff_team(hackathon, team_pk):
    return get_object_or_404(GenericHackathonTeam, hackathon=hackathon, pk=team_pk)


def _ensure_leader(team):
    """Keep the leader a current member: hand it to the longest-standing member, or clear it."""
    member_ids = list(team.members.order_by('id').values_list('id', flat=True))
    if team.leader_id in member_ids:
        return
    team.leader_id = member_ids[0] if member_ids else None
    team.save(update_fields=['leader'])


def _clear_pitch_if_empty(team):
    if not team.members.exists() and team.pitch_room_id is not None:
        room = team.pitch_room
        team.pitch_room, team.pitch_at, team.pitch_order = None, None, None
        team.save(update_fields=['pitch_room', 'pitch_at', 'pitch_order'])
        from .pitches import renumber_room
        renumber_room(room)


class GenericHackathonStaffTeamCreateView(APIView):
    """Organisers create an empty team, then add people to it."""

    permission_classes = [permissions.IsAdminUser]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        name = str(request.data.get('team_name') or '').strip()[:120]
        if not name:
            return Response({'error': 'Give the team a name.'}, status=status.HTTP_400_BAD_REQUEST)
        if GenericHackathonTeam.objects.filter(hackathon=hackathon, team_name__iexact=name).exists():
            return Response({'error': f'A team called "{name}" already exists.'}, status=status.HTTP_409_CONFLICT)
        try:
            team = GenericHackathonTeam.objects.create(hackathon=hackathon, team_name=name)
        except IntegrityError:
            return Response({'error': 'Team already exists.'}, status=status.HTTP_409_CONFLICT)
        return Response({'id': team.id, 'team_name': team.team_name, 'code': team.code}, status=status.HTTP_201_CREATED)


class GenericHackathonStaffTeamDetailView(APIView):
    """Rename a team, change its leader, or disband it."""

    permission_classes = [permissions.IsAdminUser]

    def patch(self, request, slug, team_pk):
        hackathon = _get_hackathon(slug)
        team = _staff_team(hackathon, team_pk)
        fields = []
        if 'team_name' in request.data:
            name = str(request.data.get('team_name') or '').strip()[:120]
            if not name:
                return Response({'error': 'Give the team a name.'}, status=status.HTTP_400_BAD_REQUEST)
            clash = GenericHackathonTeam.objects.filter(hackathon=hackathon, team_name__iexact=name).exclude(pk=team.pk)
            if clash.exists():
                return Response({'error': f'A team called "{name}" already exists.'}, status=status.HTTP_409_CONFLICT)
            team.team_name = name
            fields.append('team_name')
        if 'leader_id' in request.data:
            leader = team.members.filter(id=request.data.get('leader_id')).first()
            if leader is None:
                return Response({'error': 'The leader must be on the team.'}, status=status.HTTP_400_BAD_REQUEST)
            team.leader = leader
            fields.append('leader')
        if not fields:
            return Response({'error': 'Send team_name and/or leader_id.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            team.save(update_fields=fields)
        except IntegrityError:
            return Response({'error': 'That team name is taken.'}, status=status.HTTP_409_CONFLICT)
        return Response({'id': team.id, 'team_name': team.team_name, 'leader_id': team.leader_id}, status=status.HTTP_200_OK)

    def delete(self, request, slug, team_pk):
        """Disband: everyone is freed and the slot is cleared. The record stays for history."""
        hackathon = _get_hackathon(slug)
        team = _staff_team(hackathon, team_pk)
        with transaction.atomic():
            team.members.clear()
            team.join_requests.all().delete()
            team.leader = None
            team.save(update_fields=['leader'])
            _clear_pitch_if_empty(team)
        return Response({'disbanded': True}, status=status.HTTP_200_OK)


class GenericHackathonStaffTeamMembersView(APIView):
    """Put someone on a team by email, moving them off any other team in this event."""

    permission_classes = [permissions.IsAdminUser]

    def post(self, request, slug, team_pk):
        from django.contrib.auth import get_user_model

        hackathon = _get_hackathon(slug)
        team = _staff_team(hackathon, team_pk)
        email = str(request.data.get('email') or '').strip()
        user_id = request.data.get('user_id')
        User = get_user_model()
        if user_id:
            user = User.objects.filter(pk=user_id).first()
        elif email:
            user = User.objects.filter(email__iexact=email).first()
        else:
            return Response({'error': 'Send an email.'}, status=status.HTTP_400_BAD_REQUEST)
        if user is None:
            return Response(
                {'error': 'No account with that email. Ask them to sign in to the portal once first.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if team.members.filter(id=user.id).exists():
            return Response({'error': 'They are already on this team.'}, status=status.HTTP_400_BAD_REQUEST)
        if team.members.count() >= GENERIC_HACKATHON_MAX_TEAM_MEMBERS:
            return Response(
                {'error': f'That team already has {GENERIC_HACKATHON_MAX_TEAM_MEMBERS} people.'},
                status=status.HTTP_409_CONFLICT,
            )
        with transaction.atomic():
            moved_from = []
            for other in GenericHackathonTeam.objects.filter(hackathon=hackathon, members=user).exclude(pk=team.pk):
                other.members.remove(user)
                _ensure_leader(other)
                _clear_pitch_if_empty(other)
                moved_from.append(other.team_name)
            GenericHackathonJoinRequest.objects.filter(team__hackathon=hackathon, user=user).delete()
            team.members.add(user)
            _ensure_leader(team)
        return Response(
            {'added': True, 'user_id': user.id, 'moved_from': moved_from},
            status=status.HTTP_200_OK,
        )


class GenericHackathonStaffTeamMemberView(APIView):
    """Take someone off a team. The leader role passes on if they led it."""

    permission_classes = [permissions.IsAdminUser]

    def delete(self, request, slug, team_pk, user_pk):
        hackathon = _get_hackathon(slug)
        team = _staff_team(hackathon, team_pk)
        member = team.members.filter(id=user_pk).first()
        if member is None:
            return Response({'error': 'They are not on this team.'}, status=status.HTTP_404_NOT_FOUND)
        with transaction.atomic():
            team.members.remove(member)
            _ensure_leader(team)
            _clear_pitch_if_empty(team)
        return Response({'removed': True}, status=status.HTTP_200_OK)


class GenericHackathonStaffParticipantView(APIView):
    """Organisers set someone's location for them."""

    permission_classes = [permissions.IsAdminUser]

    def put(self, request, slug, user_pk):
        from django.contrib.auth import get_user_model

        hackathon = _get_hackathon(slug)
        user = get_object_or_404(get_user_model(), pk=user_pk)
        location = str(request.data.get('location') or '').strip().lower()
        if location not in dict(GenericHackathonParticipant.LOCATION_CHOICES):
            return Response({'error': 'Choose Melbourne, Sydney or Virtual.'}, status=status.HTTP_400_BAD_REQUEST)
        GenericHackathonParticipant.objects.update_or_create(
            hackathon=hackathon, user=user, defaults={'location': location},
        )
        return Response({'location': location}, status=status.HTTP_200_OK)


# Organiser announcements ------------------------------------------------------


def _announcement_fields(data):
    title = str(data.get('title') or '').strip()[:255]
    body = str(data.get('body') or '').strip()[:10000]
    if not title or not body:
        return None, Response({'error': 'Give the update a title and a message.'}, status=status.HTTP_400_BAD_REQUEST)
    return (title, body), None


class GenericHackathonStaffAnnouncementsView(APIView):
    """Organisers post an update every participant sees."""

    permission_classes = [permissions.IsAdminUser]

    def post(self, request, slug):
        hackathon = _get_hackathon(slug)
        fields, error = _announcement_fields(request.data)
        if error:
            return error
        announcement = GenericHackathonAnnouncement.objects.create(
            hackathon=hackathon, title=fields[0], body=fields[1], author=request.user,
        )
        return Response(GenericHackathonAnnouncementSerializer(announcement).data, status=status.HTTP_201_CREATED)


class GenericHackathonStaffAnnouncementView(APIView):
    """Organisers fix or remove an update."""

    permission_classes = [permissions.IsAdminUser]

    def patch(self, request, slug, announcement_pk):
        hackathon = _get_hackathon(slug)
        announcement = get_object_or_404(GenericHackathonAnnouncement, hackathon=hackathon, pk=announcement_pk)
        fields, error = _announcement_fields(request.data)
        if error:
            return error
        announcement.title, announcement.body = fields
        announcement.save(update_fields=['title', 'body', 'updated_at'])
        return Response(GenericHackathonAnnouncementSerializer(announcement).data, status=status.HTTP_200_OK)

    def delete(self, request, slug, announcement_pk):
        hackathon = _get_hackathon(slug)
        announcement = get_object_or_404(GenericHackathonAnnouncement, hackathon=hackathon, pk=announcement_pk)
        announcement.delete()
        return Response({'deleted': True}, status=status.HTTP_200_OK)


# --- Judging -------------------------------------------------------------------------------------


def _person_name(user):
    return user.full_name or user.email


def _criteria(hackathon):
    """The event's judging criteria, starting it off with the defaults the first time."""
    from .judging import DEFAULT_CRITERIA

    criteria = list(GenericHackathonJudgingCriterion.objects.filter(hackathon=hackathon))
    if criteria:
        return criteria
    with transaction.atomic():
        Hackathon.objects.select_for_update().filter(pk=hackathon.pk).first()
        criteria = list(GenericHackathonJudgingCriterion.objects.filter(hackathon=hackathon))
        if not criteria:
            GenericHackathonJudgingCriterion.objects.bulk_create([
                GenericHackathonJudgingCriterion(
                    hackathon=hackathon, label=label, help=help_text, points=points, order=order,
                )
                for order, (label, help_text, points) in enumerate(DEFAULT_CRITERIA)
            ])
            criteria = list(GenericHackathonJudgingCriterion.objects.filter(hackathon=hackathon))
    return criteria


def _judge_payload(judge, link_token=None):
    payload = {
        'id': judge.id,
        'user_id': judge.user_id,
        'full_name': judge.display_name,
        'email': judge.user.email if judge.user_id else None,
        'room_ids': sorted(room.id for room in judge.rooms.all()),
        'has_link': bool(judge.link_token_hash),
        'link_created_at': judge.link_created_at,
    }
    if link_token:
        # Only returned the moment a link is made; it can't be read back later.
        payload['link_token'] = link_token
    return payload


def _issue_link(judge):
    from .judging import hash_link_token, new_link_token

    token = new_link_token()
    judge.link_token_hash = hash_link_token(token)
    judge.link_created_at = timezone.now()
    judge.save(update_fields=['link_token_hash', 'link_created_at'])
    return token


def _signed_in_judge(hackathon, user):
    return (
        GenericHackathonJudge.objects
        .filter(hackathon=hackathon, user=user, active=True)
        .select_related('user')
        .prefetch_related('rooms')
        .first()
    )


def _link_judge(hackathon, request):
    """The active judge whose private link secret came in the X-Judge-Link header, or None."""
    from .judging import LINK_HEADER, MAX_LINK_TOKEN, hash_link_token

    token = str(request.META.get(LINK_HEADER) or '').strip()
    if not token or len(token) > MAX_LINK_TOKEN:
        return None
    return (
        GenericHackathonJudge.objects
        .filter(hackathon=hackathon, active=True, link_token_hash=hash_link_token(token))
        .select_related('user')
        .prefetch_related('rooms')
        .first()
    )


def _not_a_judge():
    return _no_store(Response({'error': 'You are not a judge for this event.'}, status=status.HTTP_403_FORBIDDEN))


def _judge_sheet(hackathon, judge):
    """What a judge sees: their rooms, the teams pitching there, and their own cards."""
    from .judging import criteria_payload, is_complete, max_total

    criteria = _criteria(hackathon)
    rooms = list(judge.rooms.all())
    teams = (
        GenericHackathonTeam.objects
        .filter(pitch_room__in=rooms)
        .prefetch_related('members')
        .order_by('pitch_at', 'pitch_order', 'team_name')
    )
    mine = {score.team_id: score for score in GenericHackathonScore.objects.filter(judge=judge)}
    by_room = {room.id: [] for room in rooms}
    for team in teams:
        score = mine.get(team.id)
        by_room[team.pitch_room_id].append({
            'id': team.id,
            'team_name': team.team_name,
            'pitch_at': team.pitch_at,
            'order': team.pitch_order,
            'members': [
                _person_name(m)
                for m in sorted(team.members.all(), key=lambda m: (m.id != team.leader_id, m.id))
            ],
            'score': (
                {
                    'scores': score.scores,
                    'recused': score.recused,
                    'comment': score.comment,
                    'updated_at': score.updated_at,
                    'complete': score.recused or is_complete(score.scores, criteria),
                }
                if score else None
            ),
        })
    return _no_store(Response(
        {
            'judge': {'name': judge.display_name},
            'criteria': criteria_payload(criteria),
            'max_total': max_total(criteria),
            'published': hackathon.pitch_schedule_published,
            'minutes': hackathon.pitch_minutes,
            'rooms': [
                {'id': room.id, 'name': room.name, 'url': room.url, 'location': room.location, 'teams': by_room[room.id]}
                for room in rooms
            ],
        },
        status=status.HTTP_200_OK,
    ))


def _save_card(request, hackathon, judge, team_pk):
    from .judging import MAX_COMMENT, clean_scores

    team = GenericHackathonTeam.objects.filter(
        hackathon=hackathon, pk=team_pk, pitch_room__in=judge.rooms.all(),
    ).first()
    if team is None:
        return _no_store(Response({'error': 'That team is not pitching in one of your rooms.'}, status=status.HTTP_404_NOT_FOUND))
    recused = request.data.get('recused') is True
    if recused:
        scores = {}
    else:
        scores, error = clean_scores(request.data.get('scores'), _criteria(hackathon))
        if error:
            return _no_store(Response({'error': error}, status=status.HTTP_400_BAD_REQUEST))
    comment = str(request.data.get('comment') or '').strip()
    if len(comment) > MAX_COMMENT:
        return _no_store(Response(
            {'error': f'Keep the comment under {MAX_COMMENT} characters.'}, status=status.HTTP_400_BAD_REQUEST,
        ))
    score, _ = GenericHackathonScore.objects.update_or_create(
        team=team, judge=judge, defaults={'scores': scores, 'recused': recused, 'comment': comment},
    )
    return _no_store(Response(
        {
            'team_id': team.id,
            'scores': score.scores,
            'recused': score.recused,
            'comment': score.comment,
            'updated_at': score.updated_at,
        },
        status=status.HTTP_200_OK,
    ))


class GenericHackathonJudgeView(APIView):
    """A signed-in judge's rooms, the teams pitching in them and their own scores so far."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        judge = _signed_in_judge(hackathon, request.user)
        return _judge_sheet(hackathon, judge) if judge else _not_a_judge()


class GenericHackathonJudgeScoreView(APIView):
    """A signed-in judge saves (or changes) their card for a team pitching in one of their rooms."""

    permission_classes = [permissions.IsAuthenticated]

    def put(self, request, slug, team_pk):
        hackathon = _get_hackathon(slug)
        judge = _signed_in_judge(hackathon, request.user)
        return _save_card(request, hackathon, judge, team_pk) if judge else _not_a_judge()


class GenericHackathonJudgeLinkView(APIView):
    """The same judging sheet for someone with a private judging link and no login.

    The link's secret comes in the X-Judge-Link header (never the URL) so it stays out of API logs.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        judge = _link_judge(hackathon, request)
        return _judge_sheet(hackathon, judge) if judge else _not_a_judge()


class GenericHackathonJudgeLinkScoreView(APIView):
    """Save a card with a private judging link."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def put(self, request, slug, team_pk):
        hackathon = _get_hackathon(slug)
        judge = _link_judge(hackathon, request)
        return _save_card(request, hackathon, judge, team_pk) if judge else _not_a_judge()


def _staff_judge(hackathon, judge_pk):
    return get_object_or_404(
        GenericHackathonJudge.objects.select_related('user').prefetch_related('rooms'),
        hackathon=hackathon, pk=judge_pk, active=True,
    )


class GenericHackathonStaffJudgesView(APIView):
    """Organisers list judges and add one: by email (they sign in) or by name (they get a private link)."""

    permission_classes = [permissions.IsAdminUser]

    def get(self, request, slug):
        hackathon = _get_hackathon(slug)
        judges = (
            GenericHackathonJudge.objects
            .filter(hackathon=hackathon, active=True)
            .select_related('user')
            .prefetch_related('rooms')
            .order_by('created_at', 'id')
        )
        rooms = GenericHackathonPitchRoom.objects.filter(hackathon=hackathon)
        return _no_store(Response(
            {
                'judges': [_judge_payload(judge) for judge in judges],
                'rooms': [{'id': r.id, 'name': r.name, 'location': r.location} for r in rooms],
            },
            status=status.HTTP_200_OK,
        ))

    def post(self, request, slug):
        from django.contrib.auth import get_user_model

        hackathon = _get_hackathon(slug)
        email = str(request.data.get('email') or '').strip()
        name = str(request.data.get('name') or '').strip()
        if len(name) > 120:
            return Response({'error': 'Keep the name to 120 characters.'}, status=status.HTTP_400_BAD_REQUEST)
        link_token = None
        if email:
            user = get_user_model().objects.filter(email__iexact=email).first()
            if user is None:
                return Response(
                    {
                        'error': 'No account with that email. Ask them to sign in to the portal once, '
                        'or add them by name to give them a judging link instead.',
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )
            judge = GenericHackathonJudge.objects.filter(hackathon=hackathon, user=user).first()
            created = judge is None or not judge.active
            if judge is None:
                judge = GenericHackathonJudge.objects.create(hackathon=hackathon, user=user, name=name)
            elif not judge.active:
                judge.active = True
                judge.save(update_fields=['active'])
        elif name:
            judge = GenericHackathonJudge.objects.create(hackathon=hackathon, name=name)
            created = True
            link_token = _issue_link(judge)
        else:
            return _no_store(Response({'error': 'Send an email or a name.'}, status=status.HTTP_400_BAD_REQUEST))
        if request.data.get('with_link') is True and link_token is None:
            link_token = _issue_link(judge)
        room_ids = request.data.get('room_ids')
        if isinstance(room_ids, list):
            judge.rooms.set(GenericHackathonPitchRoom.objects.filter(
                hackathon=hackathon, id__in=[r for r in room_ids if isinstance(r, int) and not isinstance(r, bool)],
            ))
        return _no_store(Response(
            {'judge': _judge_payload(judge, link_token), 'created': created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        ))


class GenericHackathonStaffJudgeView(APIView):
    """Organisers choose a judge's rooms, or stop them judging. Their past scores stay."""

    permission_classes = [permissions.IsAdminUser]

    def put(self, request, slug, judge_pk):
        hackathon = _get_hackathon(slug)
        judge = _staff_judge(hackathon, judge_pk)
        room_ids = request.data.get('room_ids')
        if not isinstance(room_ids, list) or not all(isinstance(r, int) and not isinstance(r, bool) for r in room_ids):
            return Response({'error': 'Send room_ids as a list.'}, status=status.HTTP_400_BAD_REQUEST)
        rooms = list(GenericHackathonPitchRoom.objects.filter(hackathon=hackathon, id__in=room_ids))
        if len(rooms) != len(set(room_ids)):
            return Response({'error': 'One of those rooms no longer exists. Reload and try again.'}, status=status.HTTP_400_BAD_REQUEST)
        judge.rooms.set(rooms)
        return Response({'judge': _judge_payload(judge)}, status=status.HTTP_200_OK)

    def delete(self, request, slug, judge_pk):
        hackathon = _get_hackathon(slug)
        judge = _staff_judge(hackathon, judge_pk)
        judge.active = False
        judge.link_token_hash = ''
        judge.link_created_at = None
        judge.save(update_fields=['active', 'link_token_hash', 'link_created_at'])
        judge.rooms.clear()
        return Response({'removed': True}, status=status.HTTP_200_OK)


class GenericHackathonStaffJudgeLinkView(APIView):
    """Make a new private judging link (the old one stops working), or turn the link off."""

    permission_classes = [permissions.IsAdminUser]

    def post(self, request, slug, judge_pk):
        hackathon = _get_hackathon(slug)
        judge = _staff_judge(hackathon, judge_pk)
        token = _issue_link(judge)
        return _no_store(Response({'judge': _judge_payload(judge, token)}, status=status.HTTP_200_OK))

    def delete(self, request, slug, judge_pk):
        hackathon = _get_hackathon(slug)
        judge = _staff_judge(hackathon, judge_pk)
        if not judge.user_id:
            return Response(
                {'error': 'This judge has no account, so the link is how they judge. Remove the judge instead.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        judge.link_token_hash = ''
        judge.link_created_at = None
        judge.save(update_fields=['link_token_hash', 'link_created_at'])
        return Response({'judge': _judge_payload(judge)}, status=status.HTTP_200_OK)


class GenericHackathonStaffScoresView(APIView):
    """Every team's scores, averages and ranking (staff only)."""

    permission_classes = [permissions.IsAdminUser]

    def get(self, request, slug):
        from .judging import criteria_payload, is_complete, max_total, rank, summarise, weighted

        hackathon = _get_hackathon(slug)
        criteria = _criteria(hackathon)
        teams = list(
            GenericHackathonTeam.objects
            .filter(hackathon=hackathon, members__isnull=False)
            .distinct()
            .select_related('pitch_room')
        )
        by_team = {team.id: [] for team in teams}
        for score in (
            GenericHackathonScore.objects
            .filter(team__hackathon=hackathon)
            .select_related('judge', 'judge__user')
            .order_by('updated_at')
        ):
            if score.team_id in by_team:
                by_team[score.team_id].append(score)
        rows = []
        for team in teams:
            scores = by_team[team.id]
            rows.append({
                'id': team.id,
                'team_name': team.team_name,
                'room_name': team.pitch_room.name if team.pitch_room_id else None,
                'pitch_at': team.pitch_at,
                **summarise([{'scores': s.scores, 'recused': s.recused} for s in scores], criteria),
                'scores': [
                    {
                        'judge_id': s.judge_id,
                        'judge_name': s.judge.display_name,
                        'still_judge': s.judge.active,
                        'scores': s.scores,
                        'recused': s.recused,
                        'total': None if s.recused else weighted(s.scores, criteria),
                        'complete': s.recused or is_complete(s.scores, criteria),
                        'comment': s.comment,
                        'updated_at': s.updated_at,
                    }
                    for s in scores
                ],
            })
        return _no_store(Response(
            {'criteria': criteria_payload(criteria), 'max_total': max_total(criteria), 'teams': rank(rows)},
            status=status.HTTP_200_OK,
        ))


class GenericHackathonStaffCriteriaView(APIView):
    """Organisers read and replace the judging criteria. Scores for removed criteria stop counting."""

    permission_classes = [permissions.IsAdminUser]

    def get(self, request, slug):
        from .judging import criteria_payload, max_total

        hackathon = _get_hackathon(slug)
        criteria = _criteria(hackathon)
        return _no_store(Response(
            {'criteria': criteria_payload(criteria), 'max_total': max_total(criteria)},
            status=status.HTTP_200_OK,
        ))

    def put(self, request, slug):
        from .judging import MAX_CRITERIA, MAX_POINTS, criteria_payload, max_total

        hackathon = _get_hackathon(slug)
        rows = request.data.get('criteria')
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CRITERIA:
            return Response(
                {'error': f'Send between 1 and {MAX_CRITERIA} criteria.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        cleaned = []
        for index, row in enumerate(rows, start=1):
            row = row if isinstance(row, dict) else {}
            label = str(row.get('label') or '').strip()
            help_text = str(row.get('help') or '').strip()
            if not label:
                return Response({'error': f'Criterion {index} needs a name.'}, status=status.HTTP_400_BAD_REQUEST)
            if len(label) > 80 or len(help_text) > 300:
                return Response(
                    {'error': f'Keep criterion {index} to 80 characters and its description to 300.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            points = row.get('points')
            if isinstance(points, str) and points.strip().isdigit():
                points = int(points.strip())
            if isinstance(points, bool) or not isinstance(points, int) or not 1 <= points <= MAX_POINTS:
                return Response(
                    {'error': f'Give criterion {index} between 1 and {MAX_POINTS} points.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            criterion_id = row.get('id')
            if isinstance(criterion_id, bool) or not isinstance(criterion_id, int):
                criterion_id = None
            cleaned.append((criterion_id, label, help_text, points))
        if len({label.lower() for _, label, _, _ in cleaned}) != len(cleaned):
            return Response({'error': 'Give each criterion a different name.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            existing = {c.id: c for c in GenericHackathonJudgingCriterion.objects.filter(hackathon=hackathon)}
            kept = set()
            for order, (criterion_id, label, help_text, points) in enumerate(cleaned):
                criterion = existing.get(criterion_id) or GenericHackathonJudgingCriterion(hackathon=hackathon)
                criterion.label, criterion.help, criterion.points, criterion.order = label, help_text, points, order
                criterion.save()
                kept.add(criterion.id)
            GenericHackathonJudgingCriterion.objects.filter(
                id__in=[cid for cid in existing if cid not in kept],
            ).delete()
        criteria = list(GenericHackathonJudgingCriterion.objects.filter(hackathon=hackathon))
        return Response({'criteria': criteria_payload(criteria), 'max_total': max_total(criteria)}, status=status.HTTP_200_OK)
