from django.urls import path

from . import studio_views as views

urlpatterns = [
    path("capabilities/", views.StudioCapabilitiesView.as_view()),
    path("deals/", views.DealsView.as_view()),
    path("deals/<uuid:deal_id>/", views.DealView.as_view()),
    path("deals/<uuid:deal_id>/transition/", views.TransitionView.as_view()),
    path("deals/<uuid:deal_id>/email/preview/", views.EmailPreviewView.as_view()),
    path("deals/<uuid:deal_id>/email/send/", views.EmailSendView.as_view()),
    path("deals/<uuid:deal_id>/notes/", views.NotesView.as_view()),
    path("deals/<uuid:deal_id>/contacts/", views.RoleView.as_view()),
    path("deals/<uuid:deal_id>/contacts/<uuid:link_id>/", views.RoleView.as_view()),
    path("prospects/", views.ProspectDiscoveryView.as_view()),
    path("prospects/import/", views.ProspectImportView.as_view()),
    path("accounts/", views.AccountsView.as_view()),
    path("accounts/<uuid:account_id>/", views.AccountView.as_view()),
    path("accounts/<uuid:account_id>/contacts/", views.RoleView.as_view()),
    path("accounts/<uuid:account_id>/contacts/<uuid:link_id>/", views.RoleView.as_view()),
    path("contacts/", views.ContactsSearchView.as_view()),
    path("owners/", views.OwnersView.as_view()),
]
