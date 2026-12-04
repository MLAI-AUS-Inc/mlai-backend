"""Private mentor introduction endpoints; all identity is session-derived."""
from rest_framework.response import Response

from mentoring import introduction_service as intro
from .mentoring_views import MentoringBaseView, _body


class IntroductionView(MentoringBaseView):
    owner = True

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not intro.enabled(request.user, owner=self.owner):
            intro.reject('mentor_introduction_unavailable', 'Video introductions are unavailable.', 404)

    def handle_exception(self, exc):
        from google.api_core.exceptions import GoogleAPIError
        from google.auth.exceptions import GoogleAuthError
        if isinstance(exc, (GoogleAPIError, GoogleAuthError, OSError)):
            return Response({'code': 'storage_unavailable', 'detail': 'Media storage is unavailable. Please retry.'}, status=503)
        return super().handle_exception(exc)


class IntroStatus(IntroductionView):
    def get(self, request):
        return Response(intro.owner_status(request.user))


class IntroUpload(IntroductionView):
    def post(self, request):
        return Response(intro.begin(request.user, _body(request)))


class IntroComplete(IntroductionView):
    def post(self, request, version):
        return Response(intro.complete(request.user, version, _body(request)))


class IntroFraming(IntroductionView):
    def put(self, request, version):
        return Response(intro.edit_framing(request.user, version, _body(request)))


class IntroCaptions(IntroductionView):
    def put(self, request, version):
        return Response(intro.captions(request.user, version, _body(request)))


class IntroOwnerPlayback(IntroductionView):
    def get(self, request, version):
        return Response(intro.owner_playback(request.user, version))


class IntroMutation(IntroductionView):
    action = ''

    def post(self, request, version):
        return Response(intro.change(request.user, version, _body(request), self.action))


class IntroRemoval(IntroductionView):
    action = ''

    def delete(self, request, version):
        return Response(intro.change(request.user, version, _body(request), self.action))


class IntroPosters(IntroductionView):
    owner = False
    community_chat_throttle_scope = 'community_chat_mentoring'

    def post(self, request):
        return Response(intro.posters(request.user, _body(request)))


class IntroMemberPlayback(IntroductionView):
    owner = False
    preview = False

    def get(self, request, mentor_id):
        return Response(intro.member_playback(request.user, mentor_id, request.query_params.get('version'), self.preview))
