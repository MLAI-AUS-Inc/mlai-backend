"""Founder endpoints for "Who can read your private updates"."""
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from founder_tools import startup_team, update_viewers

from .views import ChatStartupAccess


class ViewerAccess(ChatStartupAccess):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not update_viewers.enabled():
            raise NotFound("Private sharing is not available yet.")
        self.organization = self.company.organization
        if self.organization is None:
            raise NotFound("Startup not found.")
        if not startup_team.member_may_publish(request.user, self.organization):
            raise PermissionDenied("Only people who can publish updates can change who reads them.")

    def handle_exception(self, exc):
        if isinstance(exc, update_viewers.ShareError):
            return Response({"code": exc.code, "detail": exc.message}, status=exc.status)
        return super().handle_exception(exc)

    def panel(self, request, status=200, **extra):
        return Response({**update_viewers.panel(self.organization, viewer_user=request.user), **extra}, status=status)


class ViewersView(ViewerAccess, APIView):
    def get(self, request):
        return self.panel(request)

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        note = data.get("note") or ""
        added = 0
        if data.get("personIds"):
            added += len(update_viewers.add_people(self.organization, actor=request.user,
                                                   person_ids=data["personIds"], note=note))
        if data.get("emails"):
            added += len(update_viewers.add_emails(self.organization, actor=request.user,
                                                   emails=data["emails"], note=note))
        if data.get("group"):
            update_viewers.add_group(self.organization, actor=request.user, group=data["group"])
            added += 1
        if not any(data.get(key) for key in ("personIds", "emails", "group")):
            raise update_viewers.ShareError("nothing_to_add", "Choose someone to invite.")
        return self.panel(request, added=added)


class ViewerView(ViewerAccess, APIView):
    def delete(self, request, viewer_id):
        update_viewers.remove(self.organization, viewer_id)
        return self.panel(request)


class ViewerResendView(ViewerAccess, APIView):
    def post(self, request, viewer_id):
        update_viewers.resend(self.organization, viewer_id)
        return self.panel(request)


class ViewerSuggestionsView(ViewerAccess, APIView):
    def get(self, request):
        return Response(update_viewers.suggestions(self.organization, viewer_user=request.user))
