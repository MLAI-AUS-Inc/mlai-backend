"""Protected shared training transport; no dependency on Volunteer views or flags."""
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.response import Response
from .views_boundary import TrainingAccountView
from . import access,services
from .contracts import TrainingError

class TrainingView(TrainingAccountView):
    allow_disabled=False
    def initial(self,request,*args,**kwargs):
        super().initial(request,*args,**kwargs)
        if not self.allow_disabled and not access.enabled():
            raise TrainingError("training_disabled",404)
    def headers_for(self,request):return request.headers.get("Idempotency-Key"),request.headers.get("If-Match")
    def response(self,value,status=200):
        result=Response(value,status=status)
        if isinstance(value,dict) and value.get("etag"):result["ETag"]=value["etag"]
        return result

class ProgrammeListView(TrainingView):
    allow_disabled=True
    def get(self,request):return self.response(services.list_programmes(request.user))

class SummaryView(TrainingView):
    allow_disabled=True
    def get(self,request,programme_slug):return self.response(services.summary(request.user,programme_slug))

class CatalogueView(SummaryView):pass

class AssessmentView(TrainingView):
    def post(self,request,programme_slug):return self.response(services.assessment_attempt(request.user,programme_slug,request.data,*self.headers_for(request)))

class EnrollmentView(TrainingView):
    def get(self,request,programme_slug,enrollment_id):
        p=access.programme_for(request.user,programme_slug)
        return self.response(services.enrollment_dto(services.enrollment_for(request.user,enrollment_id,p)))
    def post(self,request,programme_slug,enrollment_id=None):
        if enrollment_id is not None:raise MethodNotAllowed("POST")
        return self.response(services.enroll(request.user,programme_slug,request.data,*self.headers_for(request)),201)

class StepView(TrainingView):
    def put(self,request,programme_slug,enrollment_id,step_id):return self.response(services.submit_step(request.user,programme_slug,enrollment_id,step_id,request.data,*self.headers_for(request)))

class CompleteView(TrainingView):
    def post(self,request,programme_slug,enrollment_id):return self.response(services.complete(request.user,programme_slug,enrollment_id,request.data,*self.headers_for(request)))

class BadgesView(TrainingView):
    allow_disabled=True
    def get(self,request,programme_slug):
        members=request.query_params.get("member_ids");keys=request.query_params.get("public_keys")
        return self.response(services.badges(request.user,programme_slug,members.split(",") if members is not None else None,keys.split(",") if keys is not None else None))

class RosterView(TrainingView):
    def get(self,request,programme_slug):
        try:offset=int(request.query_params.get("offset",0));limit=int(request.query_params.get("limit",20))
        except (ValueError,TypeError):raise TrainingError("invalid_pagination") from None
        return self.response(services.roster(request.user,programme_slug,offset=offset,limit=limit))

class RevokeView(TrainingView):
    def post(self,request,programme_slug,certification_id):return self.response(services.revoke(request.user,programme_slug,certification_id,request.data,*self.headers_for(request)))
