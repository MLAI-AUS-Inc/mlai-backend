"""Training routes, composed below the existing Volunteer account boundary."""
from django.urls import path
from django.conf import settings

if getattr(settings,"COMMUNITY_CHAT_TRAINING_ENABLED",False):
    from . import views
    urlpatterns=[
        path("training/summary/",views.SummaryView.as_view()),
        path("training/catalogue/",views.CatalogueView.as_view()),
        path("training/ethics/attempts/",views.EthicsView.as_view()),
        path("training/enrollments/",views.EnrollmentsView.as_view()),
        path("training/enrollments/<uuid:enrollment_id>/",views.EnrollmentsView.as_view()),
        path("training/enrollments/<uuid:enrollment_id>/steps/<slug:step_id>/",views.StepView.as_view()),
        path("training/enrollments/<uuid:enrollment_id>/complete/",views.CompleteView.as_view()),
        path("availability/",views.AvailabilityView.as_view()),
        path("certifications/badges/",views.BadgesView.as_view()),
        path("manage/volunteers/",views.RosterView.as_view()),
        path("manage/volunteers/<int:member_id>/restriction/",views.RestrictionView.as_view()),
        path("manage/certifications/<uuid:certification_id>/revoke/",views.RevokeView.as_view()),
        path("events/<str:event_id>/briefing/",views.BriefingView.as_view()),
        path("manage/events/<str:event_id>/briefing/",views.ManageBriefingView.as_view()),
        path("manage/events/<str:event_id>/briefing/access/",views.BriefingAccessView.as_view()),
    ]
else:
    from training import disabled_views as views
    urlpatterns=[
        path("training/summary/",views.VolunteerSummaryView.as_view()),
        path("training/catalogue/",views.VolunteerSummaryView.as_view()),
        path("certifications/badges/",views.BadgesView.as_view()),
        path("training/<path:unavailable>",views.DisabledView.as_view()),
    ]
