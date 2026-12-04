"""Protected account/session API; no client identity or grading authority."""
from django.conf import settings
from rest_framework.response import Response
from ..views import VolunteerView
from . import access,services
from .contracts import TrainingError


class TrainingView(VolunteerView):
    allow_disabled=False
    def initial(self,request,*args,**kwargs):
        super().initial(request,*args,**kwargs)
        access.scope(request.user,feature=not self.allow_disabled)
    def handle_exception(self,error):
        if isinstance(error,TrainingError):return Response({"error":error.code,"detail":error.code},status=error.status)
        return super().handle_exception(error)
    def finalize_response(self,request,response,*args,**kwargs):
        response=super().finalize_response(request,response,*args,**kwargs)
        response["Cache-Control"]="private, no-store"
        return response
    def mutation_headers(self,request):
        return request.headers.get("Idempotency-Key"),request.headers.get("If-Match")
    def response(self,value,status=200):
        result=Response(value,status=status,headers={"Cache-Control":"private, no-store"})
        if isinstance(value,dict) and value.get("etag"):result["ETag"]=value["etag"]
        return result


class SummaryView(TrainingView):
    allow_disabled=True
    def get(self,request):return self.response(services.summary(request.user))


class CatalogueView(TrainingView):
    def get(self,request):
        summary=services.summary(request.user)
        return self.response({"tracks":summary["tracks"],"ethics":summary["ethics"]})


class EthicsView(TrainingView):
    def post(self,request):
        return self.response(services.ethics_attempt(request.user,request.data,*self.mutation_headers(request)))


class EnrollmentsView(TrainingView):
    def post(self,request):return self.response(services.enroll(request.user,request.data,*self.mutation_headers(request)),201)
    def get(self,request,enrollment_id):
        record=services.enrollment_for(request.user,enrollment_id,access.scope(request.user))
        return self.response(services.enrollment_dto(record))


class StepView(TrainingView):
    def put(self,request,enrollment_id,step_id):
        return self.response(services.submit_step(request.user,enrollment_id,step_id,request.data,*self.mutation_headers(request)))


class CompleteView(TrainingView):
    def post(self,request,enrollment_id):
        return self.response(services.complete(request.user,enrollment_id,request.data,*self.mutation_headers(request)))


class AvailabilityView(TrainingView):
    def get(self,request):return self.response(services.get_availability(request.user))
    def put(self,request):return self.response(services.put_availability(request.user,request.data,*self.mutation_headers(request)))


class BadgesView(TrainingView):
    allow_disabled=True
    def get(self,request):
        members=request.query_params.get("member_ids")
        keys=request.query_params.get("public_keys")
        return self.response(services.badges(request.user,members.split(",") if members is not None else None,
                                              keys.split(",") if keys is not None else None))


class RosterView(TrainingView):
    def get(self,request):
        try:offset=int(request.query_params.get("offset",0));limit=int(request.query_params.get("limit",20))
        except (ValueError,TypeError):raise TrainingError("invalid_pagination") from None
        return self.response(services.roster(request.user,track=request.query_params.get("track","events"),
            availability=request.query_params.get("availability"),offset=offset,limit=limit))


class RevokeView(TrainingView):
    def post(self,request,certification_id):
        return self.response(services.revoke(request.user,certification_id,request.data,*self.mutation_headers(request)))


class BriefingView(TrainingView):
    manage=False
    def get(self,request,event_id):return self.response(services.get_briefing(request.user,event_id,manage=self.manage))
    def put(self,request,event_id):
        if not self.manage:raise TrainingError("not_authorised",403)
        return self.response(services.put_briefing(request.user,event_id,request.data,*self.mutation_headers(request)))


class ManageBriefingView(BriefingView):
    manage=True


class BriefingAccessView(TrainingView):
    def get(self,request,event_id):return self.response(services.briefing_access(request.user,event_id))
    def post(self,request,event_id):
        return self.response(services.set_briefing_access(request.user,event_id,request.data,*self.mutation_headers(request)))


class RestrictionView(TrainingView):
    def post(self,request,member_id):
        return self.response(services.set_restriction(request.user,member_id,request.data,*self.mutation_headers(request)))
