"""Authenticated Chat facade for team membership; tokens stay in request bodies."""
from math import ceil

from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from community_chat.my_startup_views import MyStartupAccess
from . import membership, startup_email_invitations as invitations, startup_team as teams


class _TeamAccess(MyStartupAccess, APIView):
    """Reuse exact Origin/authentication, account throttles and private responses."""
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self.company is not None and not (
            membership.shared_workspace(self.company.organization) or teams.enabled()
        ):
            raise NotFound('Not found.')

    def handle_exception(self, exc):
        if isinstance(exc, teams.TeamError):
            payload = {'detail': exc.detail, 'reason': exc.reason}
            if exc.retry_at:
                payload['retryAt'] = exc.retry_at.isoformat()
            response = Response(payload, status=exc.status)
            if exc.retry_at and exc.status == 429:
                response["Retry-After"] = str(max(1, ceil((exc.retry_at - timezone.now()).total_seconds())))
            return response
        return super().handle_exception(exc)


class TeamView(_TeamAccess):
    """Read owner management fields or a member's names-only team list."""
    passive_session_read = True

    def get(self, request):
        return Response(teams.team_payload(organization=self.company.organization,
                                           user=request.user, company=self.company))


class JoinRequestView(_TeamAccess):
    """Exchange a user-bound opaque reference for a status-only join request."""
    passive_session_read = True
    requires_company = False
    account_scoped_reads = True

    def get(self, request):
        return Response({"requests": teams.requested_teams(request.user)})

    def post(self, request):
        return Response(teams.request_join(user=request.user, join_reference=request.data.get('joinReference')), status=202)


class JoinRequestStatusView(_TeamAccess):
    """Read a caller-bound result without replaying a membership action."""
    requires_company = False
    parser_classes = (JSONParser,)

    def post(self, request):
        data = request.data
        if set(data) not in ({'domain'}, {'joinReference'}) or not all(isinstance(v, str) for v in data.values()):
            raise ValidationError('Provide a single domain or join reference.')
        return Response(teams.join_request_status(
            user=request.user, domain=data.get('domain'), join_reference=data.get('joinReference'),
        ))


class JoinRequestDecisionView(_TeamAccess):
    """The current pinned owner explicitly approves or declines one request."""
    def post(self, request, request_id):
        return Response(teams.decide_request(organization=self.company.organization, user=request.user,
            request_id=request_id, decision=request.data.get('decision')))


class TeamMemberView(_TeamAccess):
    """Owner permissions or immediate owner removal/member self-leave."""
    def patch(self, request, member_id):
        return Response(teams.update_member(organization=self.company.organization, user=request.user,
            member_id=member_id, rights=request.data.get('rights')))

    def delete(self, request, member_id):
        return Response(teams.update_member(organization=self.company.organization, user=request.user,
            member_id=member_id, remove=True))


class InviteLinkView(_TeamAccess):
    """Return one fragment invite or revoke the previous hash."""
    def post(self, request):
        return Response(teams.invite_link(organization=self.company.organization, user=request.user,
            action=request.data.get('action')))


class InviteJoinView(_TeamAccess):
    """Join with a token posted in the body and a verified signed-in account."""
    requires_company = False

    def post(self, request):
        return Response(teams.join_invite(user=request.user, token=request.data.get('token')), status=202)


class TeamInvitationView(_TeamAccess):
    """Queue a personal invitation for the selected startup."""

    def post(self, request):
        return Response(invitations.send_invitation(self.company, request.user, email=request.data.get('email')),
                        status=202)


class TeamInvitationResendView(_TeamAccess):
    """Queue a new generation of a pending invitation."""

    def post(self, request, invitation_id):
        return Response(invitations.send_invitation(self.company, request.user, invitation_id=invitation_id,
                                                   action_id=request.data.get('actionId')), status=202)


class TeamInvitationCancelView(_TeamAccess):
    """Cancel a pending invitation from the selected startup."""

    def delete(self, request, invitation_id):
        return Response(invitations.cancel(self.company, request.user, invitation_id))


class TeamInvitationAcceptView(_TeamAccess):
    """Use only the verified account and the UUID from the email to resolve the startup."""

    requires_company = False
    account_scoped_reads = True

    def get(self, request, public_id):
        return Response(invitations.accept(request.user, public_id))

    def post(self, request, public_id):
        return Response(invitations.accept(request.user, public_id, confirm=True))
