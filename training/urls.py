from django.urls import path
from django.conf import settings

PREFIX="programmes/<slug:programme_slug>/"
if getattr(settings,"COMMUNITY_CHAT_TRAINING_ENABLED",False):
    from . import views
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
else:
    from . import disabled_views as views
    urlpatterns=[
        path("programmes/",views.ProgrammeListView.as_view()),
        path(PREFIX+"summary/",views.SummaryView.as_view()),
        path(PREFIX+"catalogue/",views.SummaryView.as_view()),
        path(PREFIX+"certifications/badges/",views.BadgesView.as_view()),
        path(PREFIX+"<path:unavailable>",views.DisabledView.as_view()),
    ]
