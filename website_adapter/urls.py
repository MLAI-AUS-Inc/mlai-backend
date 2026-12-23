from django.urls import path

from . import views

urlpatterns = [
    path("jobs/claim/", views.ClaimView.as_view(), name="website-job-claim"),
    path("jobs/<uuid:job_id>/beat/", views.BeatView.as_view(), name="website-job-beat"),
    path("jobs/<uuid:job_id>/contents/", views.ContentsView.as_view(), name="website-job-contents"),
    path("jobs/<uuid:job_id>/token/", views.TokenView.as_view(), name="website-job-token"),
    path("jobs/<uuid:job_id>/files/", views.FilesView.as_view(), name="website-job-files"),
    path("jobs/<uuid:job_id>/finish/", views.FinishView.as_view(), name="website-job-finish"),
]
