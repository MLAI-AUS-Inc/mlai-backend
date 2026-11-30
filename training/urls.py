from django.urls import path
from . import views

PREFIX="programmes/<slug:programme_slug>/"
urlpatterns=[
    path("programmes/",views.ProgrammeListView.as_view()),
    path(PREFIX+"summary/",views.SummaryView.as_view()),
    path(PREFIX+"catalogue/",views.CatalogueView.as_view()),
    path(PREFIX+"assessments/attempts/",views.AssessmentView.as_view()),
    path(PREFIX+"enrollments/",views.EnrollmentView.as_view()),
    path(PREFIX+"enrollments/<uuid:enrollment_id>/",views.EnrollmentView.as_view()),
    path(PREFIX+"enrollments/<uuid:enrollment_id>/steps/<slug:step_id>/",views.StepView.as_view()),
    path(PREFIX+"enrollments/<uuid:enrollment_id>/complete/",views.CompleteView.as_view()),
    path(PREFIX+"certifications/badges/",views.BadgesView.as_view()),
    path(PREFIX+"manage/learners/",views.RosterView.as_view()),
    path(PREFIX+"manage/certifications/<uuid:certification_id>/revoke/",views.RevokeView.as_view()),
]
