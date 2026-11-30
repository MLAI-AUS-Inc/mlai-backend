"""Schema-independent authenticated account boundary shared by both rollout states."""
from django.db import IntegrityError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from core.authentication import CustomJWTAuthentication
from community_chat.authentication import CommunityChatAccountAuthentication
from community_chat.throttles import CommunityChatScopedThrottle
from . import access
from .contracts import TrainingError


class TrainingAccountView(APIView):
    authentication_classes=(CommunityChatAccountAuthentication,CustomJWTAuthentication)
    permission_classes=(IsAuthenticated,)
    throttle_classes=(CommunityChatScopedThrottle,)
    community_chat_throttle_scope="community_chat_home"
    def initial(self,request,*args,**kwargs):
        super().initial(request,*args,**kwargs)
        access.scope(request.user,feature=False)
    def handle_exception(self,error):
        if isinstance(error,TrainingError):return Response({"error":error.code,"detail":error.code},status=error.status)
        if isinstance(error,IntegrityError):return Response({"error":"conflict"},status=409)
        return super().handle_exception(error)
    def finalize_response(self,request,response,*args,**kwargs):
        result=super().finalize_response(request,response,*args,**kwargs)
        result["Cache-Control"]="private, no-store"
        return result
