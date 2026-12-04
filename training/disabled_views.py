"""Protected disabled routes without importing the schema-bearing training app."""
from django.conf import settings
from rest_framework.response import Response
from .views_boundary import TrainingAccountView
from . import access,disabled_contracts


class DisabledView(TrainingAccountView):
    def unavailable(self,request,*args,**kwargs):
        return Response({"error":"training_disabled","detail":"training_disabled"},status=404)
    get=post=put=patch=delete=unavailable


class ProgrammeListView(DisabledView):
    def get(self,request):return Response({"results":[]})


class SummaryView(DisabledView):
    volunteer=False
    def get(self,request,**kwargs):
        return Response(disabled_contracts.summary(request.user,access.scope(request.user,feature=False),
            settings.COMMUNITY_CHAT_RELAY_URL,volunteer=self.volunteer))


class VolunteerSummaryView(SummaryView):
    volunteer=True


class BadgesView(DisabledView):
    def get(self,request,**kwargs):
        members=request.query_params.get("member_ids");keys=request.query_params.get("public_keys")
        return Response(disabled_contracts.badges(members.split(",") if members is not None else None,
            keys.split(",") if keys is not None else None))
