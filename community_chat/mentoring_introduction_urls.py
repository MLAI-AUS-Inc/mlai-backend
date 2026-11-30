from django.urls import path
from django.db import transaction

from . import mentoring_introduction_views as views


def route(pattern, view, **kwargs):
    return path(pattern, transaction.non_atomic_requests(view.as_view(**kwargs)))


base = 'mentor/profile/introduction/'
urlpatterns = [
    route(base, views.IntroStatus),
    route(base + 'uploads/', views.IntroUpload),
    route(base + 'uploads/<uuid:version>/complete/', views.IntroComplete),
    route(base + '<uuid:version>/framing/', views.IntroFraming),
    route(base + '<uuid:version>/captions/', views.IntroCaptions),
    route(base + '<uuid:version>/playback/', views.IntroOwnerPlayback),
    route(base + '<uuid:version>/approve/', views.IntroMutation, action='approve'),
    route(base + '<uuid:version>/publish/', views.IntroMutation, action='publish'),
    route(base + '<uuid:version>/retry/', views.IntroMutation, action='retry'),
    route(base + 'drafts/<uuid:version>/', views.IntroRemoval, action='discard'),
    route(base + 'published/<uuid:version>/', views.IntroRemoval, action='remove'),
    route('mentors/introduction/posters/', views.IntroPosters),
    route('mentors/<int:mentor_id>/introduction/preview/', views.IntroMemberPlayback, preview=True),
    route('mentors/<int:mentor_id>/introduction/playback/', views.IntroMemberPlayback),
]
