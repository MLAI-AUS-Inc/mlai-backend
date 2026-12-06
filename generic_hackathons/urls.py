from django.urls import path

from . import views


urlpatterns = [
    path('credits/', views.KindnessCreditsView.as_view(), name='kindness-builder-credits'),
    path('', views.GenericHackathonDetailView.as_view(), name='generic-hackathon-detail'),
    path('me/', views.GenericHackathonParticipantView.as_view(), name='generic-hackathon-participant'),
    path('staff/teams/', views.GenericHackathonStaffTeamsView.as_view(), name='generic-hackathon-staff-teams'),
    path('team/pitch/', views.GenericHackathonTeamPitchView.as_view(), name='generic-hackathon-team-pitch'),
    path('staff/pitches/', views.GenericHackathonStaffPitchesView.as_view(), name='generic-hackathon-staff-pitches'),
    path('staff/pitches/rooms/', views.GenericHackathonStaffPitchRoomsView.as_view(), name='generic-hackathon-staff-pitch-rooms'),
    path('staff/pitches/schedule/', views.GenericHackathonStaffPitchScheduleView.as_view(), name='generic-hackathon-staff-pitch-schedule'),
    path('staff/pitches/publish/', views.GenericHackathonStaffPitchPublishView.as_view(), name='generic-hackathon-staff-pitch-publish'),
    path('staff/pitches/teams/<int:team_pk>/', views.GenericHackathonStaffTeamPitchView.as_view(), name='generic-hackathon-staff-team-pitch'),
    path('staff/teams/new/', views.GenericHackathonStaffTeamCreateView.as_view(), name='generic-hackathon-staff-team-create'),
    path('staff/teams/<int:team_pk>/', views.GenericHackathonStaffTeamDetailView.as_view(), name='generic-hackathon-staff-team'),
    path('staff/teams/<int:team_pk>/members/', views.GenericHackathonStaffTeamMembersView.as_view(), name='generic-hackathon-staff-team-members'),
    path('staff/teams/<int:team_pk>/members/<int:user_pk>/', views.GenericHackathonStaffTeamMemberView.as_view(), name='generic-hackathon-staff-team-member'),
    path('staff/participants/<int:user_pk>/', views.GenericHackathonStaffParticipantView.as_view(), name='generic-hackathon-staff-participant'),
    path('staff/announcements/', views.GenericHackathonStaffAnnouncementsView.as_view(), name='generic-hackathon-staff-announcements'),
    path('staff/announcements/<int:announcement_pk>/', views.GenericHackathonStaffAnnouncementView.as_view(), name='generic-hackathon-staff-announcement'),
    path('teams/', views.GenericHackathonTeamListCreateView.as_view(), name='generic-hackathon-teams'),
    path('team/', views.GenericHackathonCurrentTeamView.as_view(), name='generic-hackathon-current-team'),
    path('teams/join/', views.GenericHackathonJoinTeamView.as_view(), name='generic-hackathon-join-team'),
    path('team/leave/', views.GenericHackathonLeaveTeamView.as_view(), name='generic-hackathon-leave-team'),
    path('team/transfer-lead/', views.GenericHackathonTransferLeadView.as_view(), name='generic-hackathon-transfer-lead'),
    path('team/disband/', views.GenericHackathonDisbandTeamView.as_view(), name='generic-hackathon-disband-team'),
    path('team/requests/', views.GenericHackathonJoinRequestsView.as_view(), name='generic-hackathon-join-requests'),
    path('team/requests/<int:request_id>/accept/', views.GenericHackathonAcceptRequestView.as_view(), name='generic-hackathon-accept-request'),
    path('team/requests/<int:request_id>/reject/', views.GenericHackathonRejectRequestView.as_view(), name='generic-hackathon-reject-request'),
    path('team/requests/<int:request_id>/cancel/', views.GenericHackathonCancelRequestView.as_view(), name='generic-hackathon-cancel-request'),
    path('submissions/', views.GenericHackathonSubmissionListCreateView.as_view(), name='generic-hackathon-submissions'),
    path('submissions/<int:submission_id>/', views.GenericHackathonSubmissionDetailView.as_view(), name='generic-hackathon-submission-detail'),
    path('announcements/', views.GenericHackathonAnnouncementListView.as_view(), name='generic-hackathon-announcements'),
    path('resources/', views.GenericHackathonResourceListView.as_view(), name='generic-hackathon-resources'),
    path('resources/release/', views.GenericHackathonResourceReleaseView.as_view(), name='generic-hackathon-resources-release'),
]
