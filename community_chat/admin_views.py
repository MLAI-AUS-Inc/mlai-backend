"""MLAI Chat's Admin area: the shared base view and ``admin/access/``.

Every Admin endpoint subclasses ``MlaiAdminView``, which answers 403
``not_authorised`` to anyone who isn't an MLAI admin on a verified device
installation (``admin_access.is_mlai_admin_request``). Only the access
endpoints set ``admin_only = False``. Not Django's ``/admin/`` site.
"""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.authentication import CustomJWTAuthentication

from roo.permissions import mlai_admin_role

from .admin_access import AdminError, admin_sections, is_mlai_admin_request
from .authentication import CommunityChatAccountAuthentication
from .throttles import CommunityChatScopedThrottle


class MlaiAdminView(APIView):
    """Volunteer's account-session and JWT contracts, with the MLAI admin gate."""

    authentication_classes = (
        CommunityChatAccountAuthentication,
        CustomJWTAuthentication,
    )
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_admin"
    admin_only = True

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self.admin_only and not is_mlai_admin_request(request):
            raise AdminError()

    def handle_exception(self, exc):
        if isinstance(exc, AdminError):
            return Response({"error": exc.code, "outcome": exc.code}, status=exc.status)
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


class AdminAccessView(MlaiAdminView):
    """Always 200 for a signed-in account, so the client can hide the Admin tab quietly.

    Non-admins learn nothing: no flags and no sections.
    """

    admin_only = False

    def get(self, request):
        if not is_mlai_admin_request(request):
            return Response({"is_admin": False, "sections": []})
        return Response({
            "is_admin": True,
            "sections": admin_sections(request),
            "can_access_projects": mlai_admin_role(request.user) in {"admin", "superuser"},
        })


class AdminTeamView(MlaiAdminView):
    """``admin/team/``: list everyone with admin access (GET), add someone (POST)."""

    def get(self, request):
        from . import admin_team

        return Response(admin_team.list_team(request.user))

    def post(self, request):
        from . import admin_team

        data = request.data if isinstance(request.data, dict) else {}
        extra = {key: data[key] for key in ("teams", "primary_team") if key in data}
        try:
            member = admin_team.grant(
                request.user, data.get("account_id"), data.get("role"), data.get("team"), **extra,
            )
        except admin_team.TeamError as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response({"member": member})


class AdminTeamMemberView(MlaiAdminView):
    """``admin/team/<id>/``: change a role or team (PATCH), remove someone (DELETE)."""

    def patch(self, request, member_id):
        from . import admin_team

        data = request.data if isinstance(request.data, dict) else {}
        changes = {key: data[key] for key in ("role", "team", "teams", "primary_team") if key in data}
        try:
            member = admin_team.update(request.user, member_id, **changes)
        except admin_team.TeamError as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response({"member": member})

    def delete(self, request, member_id):
        from . import admin_team

        try:
            admin_team.remove(request.user, member_id)
        except admin_team.TeamError as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response({"removed": True})


class AdminTeamSearchView(MlaiAdminView):
    """``admin/team/search/?q=``: accounts to add, for those who may manage."""

    def get(self, request):
        from . import admin_team

        try:
            results = admin_team.search_accounts(request.user, request.query_params.get("q", ""))
        except admin_team.TeamError as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response({"results": results})


class AdminTeamDigestView(MlaiAdminView):
    """``admin/team/digests/<account_id>/``: turn someone's staff report on or off (PATCH).

    Keyed by account (profile id), because a superuser may have no team row.
    Managers may change anyone's; anyone else only their own.
    """

    def patch(self, request, account_id):
        from . import admin_team

        data = request.data if isinstance(request.data, dict) else {}
        try:
            member = admin_team.set_digest(
                request.user, account_id, data.get("notification"), data.get("subscribed"),
            )
        except admin_team.TeamError as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response({"member": member})


class BadgeProposalsSectionView(MlaiAdminView):
    """Shared gate for ``admin/badges/``: the ``badge_proposals`` section must be on.

    404 ``badges_disabled`` while the daily report is off, so the screens stay
    dark until rollout.
    """

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from .admin_access import badge_proposals_enabled

        if not badge_proposals_enabled(request.user):
            raise _BadgesDisabled()

    def handle_exception(self, exc):
        from .admin_badges import BadgeAdminError

        if isinstance(exc, _BadgesDisabled):
            return Response({"error": "badges_disabled"}, status=404)
        if isinstance(exc, BadgeAdminError):
            return Response({"error": exc.code}, status=exc.status)
        return super().handle_exception(exc)


class _BadgesDisabled(Exception):
    pass


class AdminBadgeProposalsView(BadgeProposalsSectionView):
    """``admin/badges/proposals/?status=proposed``: open badge proposals, oldest first."""

    def get(self, request):
        from . import admin_badges

        return Response(admin_badges.list_proposals(
            request.user, request.query_params.get("status", "proposed"), focus=request.query_params.get("focus"),
        ))


class AdminBadgeProposalView(BadgeProposalsSectionView):
    """``admin/badges/proposals/<uuid>/``: approve or skip one (POST ``{decision, version}``)."""

    def post(self, request, proposal_id):
        from . import admin_badges

        data = request.data if isinstance(request.data, dict) else {}
        return Response(admin_badges.decide(request.user, proposal_id, data.get("decision"), data.get("version")))


class AdminRecentBadgesView(BadgeProposalsSectionView):
    """``admin/badges/recent/?date=&badge=``: one report's badges (its "and N more" links)."""

    def get(self, request):
        from . import admin_badges

        return Response(admin_badges.recent(request.query_params.get("date"), request.query_params.get("badge")))


class AdminProjectsMcpView(MlaiAdminView):
    """``admin/projects-mcp/``: inspect Projects MCP readiness/grants (GET) or toggle access (PATCH)."""

    def get(self, request):
        from . import admin_projects_mcp

        return Response(admin_projects_mcp.get_status(request.user))

    def patch(self, request):
        from . import admin_projects_mcp

        data = request.data if isinstance(request.data, dict) else {}
        try:
            payload = admin_projects_mcp.set_enabled(request.user, data.get("enabled"))
        except admin_projects_mcp.ProjectsMcpAdminError as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response(payload)


class AdminProjectsMcpGrantView(MlaiAdminView):
    """``admin/projects-mcp/grants/<grant_id>/``: revoke one Projects MCP grant (DELETE)."""

    def delete(self, request, grant_id):
        from . import admin_projects_mcp

        try:
            payload = admin_projects_mcp.revoke_grant(request.user, grant_id)
        except admin_projects_mcp.ProjectsMcpAdminError as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response(payload)
