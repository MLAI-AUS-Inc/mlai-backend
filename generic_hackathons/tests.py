from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Hackathon
from .models import (
    GenericHackathonAnnouncement,
    GenericHackathonResource,
    GenericHackathonSubmission,
    GenericHackathonTeam,
)


User = get_user_model()


class GenericHackathonApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.hackathon, _ = Hackathon.objects.update_or_create(
            slug='watt-the-hack',
            defaults={
                'name': 'Watt The Hack',
                'description': 'Energy hackathon',
                'start_date': '2026-06-01',
                'end_date': '2026-12-31',
            },
        )
        self.user = User.objects.create_user(
            email='watt-user@example.com',
            first_name='Watt',
            last_name='User',
        )
        self.client.force_authenticate(user=self.user)

    def test_create_team_joins_user_and_sets_code(self):
        response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/teams/',
            {'team_name': 'Grid Builders'},
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data['created'])
        self.assertEqual(response.data['team']['team_name'], 'Grid Builders')
        self.assertRegex(response.data['team']['code'], r'^[ABCDEFGHJKMNPQRSTUVWXYZ]{6}$')
        self.assertTrue(GenericHackathonTeam.objects.get(team_name='Grid Builders').members.filter(id=self.user.id).exists())

    def test_join_while_on_a_team_is_blocked(self):
        old_team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Old Team')
        new_team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='New Team')
        old_team.members.add(self.user)

        response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/teams/join/',
            {'code': new_team.code},
            format='json',
        )

        # Phase 3: joining is a request, and you must leave your current team first.
        self.assertEqual(response.status_code, 409)
        self.assertTrue(old_team.members.filter(id=self.user.id).exists())
        self.assertFalse(new_team.members.filter(id=self.user.id).exists())

    def test_join_team_creates_pending_request(self):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Name Team')

        response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/teams/join/',
            {'code': 'Name Team'},
            format='json',
        )

        # Phase 3: a teamless user's join is a pending request, not instant membership.
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data['pending'])
        self.assertEqual(response.data['team_name'], 'Name Team')
        self.assertFalse(team.members.filter(id=self.user.id).exists())

    def test_join_team_enforces_max_six_members(self):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Full Team')
        for i in range(6):
            teammate = User.objects.create_user(email=f'full{i}@example.com')
            team.members.add(teammate)

        response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/teams/join/',
            {'code': team.code},
            format='json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['max_members'], 6)
        self.assertFalse(team.members.filter(id=self.user.id).exists())

    def test_submission_requires_team(self):
        response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/submissions/',
            {'title': 'Smart Grid', 'summary': 'A useful project'},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('team', response.data['error'].lower())

    def test_create_project_submission_and_list_team_submissions(self):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Submitters')
        team.members.add(self.user)

        create_response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/submissions/',
            {
                'title': 'Smart Grid',
                'summary': 'A useful project',
                'repository_url': 'https://github.com/example/smart-grid',
                'demo_url': 'https://example.com/demo',
            },
            format='json',
        )
        list_response = self.client.get('/api/v1/hackathons/watt-the-hack/app/submissions/')

        self.assertEqual(create_response.status_code, 201)
        self.assertEqual(create_response.data['title'], 'Smart Grid')
        self.assertEqual(create_response.data['team']['team_name'], 'Submitters')
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(len(list_response.data), 1)
        self.assertEqual(list_response.data[0]['title'], 'Smart Grid')

    def test_submission_rejects_unsupported_attachment_type(self):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='File Team')
        team.members.add(self.user)
        upload = SimpleUploadedFile('malware.exe', b'nope', content_type='application/x-msdownload')

        response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/submissions/',
            {'title': 'Attached', 'summary': 'Has a file', 'attachment': upload},
            format='multipart',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('Attachment type', response.data['error'])

    @patch('generic_hackathons.views._upload_attachment', return_value='https://files.example/submission.pdf')
    def test_submission_accepts_supported_attachment(self, mock_upload):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Upload Team')
        team.members.add(self.user)
        upload = SimpleUploadedFile('deck.pdf', b'%PDF', content_type='application/pdf')

        response = self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/submissions/',
            {'title': 'Attached', 'summary': 'Has a file', 'attachment': upload},
            format='multipart',
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['attachment_url'], 'https://files.example/submission.pdf')
        self.assertEqual(response.data['attachment_name'], 'deck.pdf')
        mock_upload.assert_called_once()

    def test_resources_and_announcements_are_authenticated_lists(self):
        GenericHackathonAnnouncement.objects.create(
            hackathon=self.hackathon,
            title='Kickoff',
            body='Welcome',
            author=self.user,
        )
        GenericHackathonResource.objects.create(
            hackathon=self.hackathon,
            title='Guide',
            summary='Read this',
            order=1,
        )

        announcement_response = self.client.get('/api/v1/hackathons/watt-the-hack/app/announcements/')
        resource_response = self.client.get('/api/v1/hackathons/watt-the-hack/app/resources/')

        self.assertEqual(announcement_response.status_code, 200)
        self.assertEqual(announcement_response.data[0]['title'], 'Kickoff')
        self.assertEqual(resource_response.status_code, 200)
        self.assertEqual(resource_response.data[0]['title'], 'Guide')

    def _create_timed_resources(self):
        kindness, _ = Hackathon.objects.update_or_create(
            slug='kindness',
            defaults={
                'name': 'Hacks of Kindness',
                'description': 'For-purpose hackathon',
                'start_date': '2026-12-04',
                'end_date': '2026-12-07',
            },
        )
        now = timezone.now()
        for title, release_at in (
            ('Always', None),
            ('Released', now - timedelta(minutes=5)),
            ('Sealed', now + timedelta(hours=1)),
        ):
            GenericHackathonResource.objects.create(
                hackathon=kindness,
                title=title,
                summary=title,
                url='https://youtu.be/abc123' if title == 'Sealed' else None,
                release_at=release_at,
            )

    def test_resources_withhold_unreleased_items_from_participants(self):
        self._create_timed_resources()

        response = self.client.get('/api/v1/hackathons/kindness/app/resources/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(item['title'] for item in response.data), ['Always', 'Released'])
        self.assertNotIn('youtu.be', str(response.data))
        self.assertIn('release_at', response.data[0])

    def test_resources_show_unreleased_items_to_staff(self):
        self._create_timed_resources()
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])

        response = self.client.get('/api/v1/hackathons/kindness/app/resources/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(item['title'] for item in response.data),
            ['Always', 'Released', 'Sealed'],
        )

    def test_staff_release_sealed_resources_now(self):
        self._create_timed_resources()
        sealed = GenericHackathonResource.objects.get(title='Sealed')
        url = '/api/v1/hackathons/kindness/app/resources/release/'

        self.assertEqual(self.client.post(url, {'all': True}, format='json').status_code, 403)

        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 400)
        response = self.client.post(url, {'ids': [sealed.id]}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['released'], 1)
        sealed.refresh_from_db()
        self.assertLessEqual(sealed.release_at, timezone.now())
        released = GenericHackathonResource.objects.get(title='Released')
        before = released.release_at
        self.client.post(url, {'all': True}, format='json')
        released.refresh_from_db()
        self.assertEqual(released.release_at, before)

    def test_admin_pdf_upload_stores_private_link(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .admin import GenericHackathonResourceAdminForm, GenericHackathonResourceAdmin
        from django.contrib.admin.sites import AdminSite

        data = {
            'hackathon': self.hackathon.id,
            'title': 'Brief',
            'summary': 'PDF brief',
            'order': 0,
        }
        not_pdf = GenericHackathonResourceAdminForm(
            data, {'pdf': SimpleUploadedFile('brief.pdf', b'hello', content_type='application/pdf')},
        )
        self.assertFalse(not_pdf.is_valid())
        self.assertIn('pdf', not_pdf.errors)

        form = GenericHackathonResourceAdminForm(
            data, {'pdf': SimpleUploadedFile('Stone & Chalk.pdf', b'%PDF-1.7 body', content_type='application/pdf')},
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        model_admin = GenericHackathonResourceAdmin(GenericHackathonResource, AdminSite())
        with patch('core.firebase_utils.upload_file_to_storage', return_value='https://files.example/brief.pdf?token=x') as upload:
            model_admin.save_model(None, obj, form, change=False)

        self.assertEqual(obj.url, 'https://files.example/brief.pdf?token=x')
        destination = upload.call_args.args[1]
        self.assertTrue(destination.startswith('generic-hackathons/watt-the-hack/resources/'))
        self.assertTrue(destination.endswith('/stone-chalk.pdf'))

    def test_current_user_reports_staff_status(self):
        response = self.client.get('/api/v1/auth/me/')
        self.assertIs(response.data['is_staff'], False)

    def _team_with_outsider_members(self):
        other = User.objects.create_user(email='other-leader@example.com', first_name='Other', last_name='Leader')
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Other Team', leader=other)
        team.members.add(other)
        return team

    def test_team_list_hides_other_teams_member_emails(self):
        own = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Own Team', leader=self.user)
        own.members.add(self.user)
        self._team_with_outsider_members()

        response = self.client.get('/api/v1/hackathons/watt-the-hack/app/teams/')

        self.assertEqual(response.status_code, 200)
        by_name = {team['team_name']: team for team in response.data}
        self.assertEqual(by_name['Own Team']['members'][0]['email'], 'watt-user@example.com')
        other_member = by_name['Other Team']['members'][0]
        self.assertIsNone(other_member['email'])
        self.assertEqual(other_member['full_name'], 'Other Leader')
        self.assertNotIn('other-leader@example.com', str(response.data))

    def test_team_list_shows_member_emails_to_staff(self):
        self._team_with_outsider_members()
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])

        response = self.client.get('/api/v1/hackathons/watt-the-hack/app/teams/')

        self.assertIn('other-leader@example.com', str(response.data))

    def test_own_submission_keeps_teammate_emails(self):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Submitters', leader=self.user)
        team.members.add(self.user)
        GenericHackathonSubmission.objects.create(
            hackathon=self.hackathon, team=team, user=self.user, title='Build', summary='Done',
        )

        response = self.client.get('/api/v1/hackathons/watt-the-hack/app/submissions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]['team']['members'][0]['email'], 'watt-user@example.com')

    def test_current_user_has_team_includes_generic_hackathon_membership(self):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Compat Team')
        team.members.add(self.user)

        response = self.client.get('/api/v1/auth/me/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.user.id)
        self.assertTrue(response.data['has_team'])


    def _deadline_team(self):
        team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name='Deadline Team')
        team.members.add(self.user)
        return team

    def _submit(self):
        return self.client.post(
            '/api/v1/hackathons/watt-the-hack/app/submissions/',
            {'title': 'Late Project', 'summary': 'Video submission', 'demo_url': 'https://youtu.be/dQw4w9WgXcQ'},
            format='json',
        )

    def test_submission_accepted_before_deadline(self):
        self._deadline_team()
        self.hackathon.submission_deadline = timezone.now() + timedelta(hours=1)
        self.hackathon.save()
        self.assertEqual(self._submit().status_code, 201)

    def test_submission_rejected_after_deadline(self):
        self._deadline_team()
        self.hackathon.submission_deadline = timezone.now() - timedelta(minutes=1)
        self.hackathon.save()
        response = self._submit()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error'], 'Submissions are closed.')
        self.assertFalse(GenericHackathonSubmission.objects.filter(title='Late Project').exists())

    def test_staff_can_submit_after_deadline(self):
        self._deadline_team()
        self.user.is_staff = True
        self.user.save()
        self.hackathon.submission_deadline = timezone.now() - timedelta(minutes=1)
        self.hackathon.save()
        self.assertEqual(self._submit().status_code, 201)

    def test_no_deadline_means_open(self):
        self._deadline_team()
        self.assertIsNone(self.hackathon.submission_deadline)
        self.assertEqual(self._submit().status_code, 201)

    def test_detail_reports_deadline(self):
        deadline = timezone.now() + timedelta(hours=2)
        self.hackathon.submission_deadline = deadline
        self.hackathon.save()
        response = self.client.get('/api/v1/hackathons/watt-the-hack/app/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['slug'], 'watt-the-hack')
        self.assertEqual(response.data['submission_deadline'], deadline)
        self.assertFalse(response.data['submissions_closed'])

    def test_detail_requires_sign_in(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get('/api/v1/hackathons/watt-the-hack/app/').status_code, 401)


@override_settings(ROO_API_KEY='roo-test-key')
class GenericHackathonAnnouncementCreateTests(TestCase):
    """POST /announcements/ — Roo bot creating announcements, gated on superuser."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.url = '/api/v1/hackathons/watt-the-hack/app/announcements/'
        self.hackathon, _ = Hackathon.objects.update_or_create(
            slug='watt-the-hack',
            defaults={
                'name': 'Watt The Hack',
                'description': 'Energy hackathon',
                'start_date': '2026-06-01',
                'end_date': '2026-12-31',
            },
        )
        # Superuser organiser, linked by slack_id so resolution needs no Slack call.
        self.superuser = User.objects.create_user(
            email='organiser@example.com', first_name='Org', last_name='Aniser',
        )
        self.superuser.is_superuser = True
        self.superuser.slack_id = 'U0SUPER123'
        self.superuser.save(update_fields=['is_superuser', 'slack_id'])
        # Ordinary participant (not a superuser).
        self.participant = User.objects.create_user(
            email='participant@example.com', first_name='Parti', last_name='Cipant',
        )
        self.participant.slack_id = 'U0PART1234'
        self.participant.save(update_fields=['slack_id'])
        # Pre-seed the Roo bot identity so author resolution needs no Slack call.
        self.bot = User.objects.create_user(email='roo@mlai.au', first_name='Roo')
        self.bot.slack_id = 'U0ROO00000'
        self.bot.save(update_fields=['slack_id'])

    def _payload(self, **overrides):
        payload = {
            'title': 'Lunch is served',
            'body': 'Pizza in the atrium at 1pm.',
            'requester_slack_id': 'U0SUPER123',
            'slack_user_id': 'U0ROO00000',
        }
        payload.update(overrides)
        return payload

    def test_superuser_can_create_announcement_authored_by_bot(self):
        response = self.client.post(
            self.url, self._payload(), format='json', HTTP_X_API_KEY='roo-test-key',
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['title'], 'Lunch is served')
        self.assertEqual(response.data['author']['name'], self.bot.full_name)
        announcement = GenericHackathonAnnouncement.objects.get(title='Lunch is served')
        self.assertEqual(announcement.hackathon, self.hackathon)
        self.assertEqual(announcement.author, self.bot)

    def test_missing_api_key_is_rejected(self):
        response = self.client.post(self.url, self._payload(), format='json')

        # No credentials at all -> DRF raises NotAuthenticated (401); a wrong key
        # would be 403. Either way the request must be rejected.
        self.assertIn(response.status_code, (401, 403))
        self.assertFalse(GenericHackathonAnnouncement.objects.filter(title='Lunch is served').exists())

    def test_non_superuser_requester_is_forbidden(self):
        response = self.client.post(
            self.url,
            self._payload(requester_slack_id='U0PART1234'),
            format='json',
            HTTP_X_API_KEY='roo-test-key',
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(GenericHackathonAnnouncement.objects.filter(title='Lunch is served').exists())

    def test_missing_body_returns_400(self):
        response = self.client.post(
            self.url, self._payload(body=''), format='json', HTTP_X_API_KEY='roo-test-key',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(GenericHackathonAnnouncement.objects.filter(title='Lunch is served').exists())

    @patch('integrations.services.slack.SlackService.get_user_profile_strict', return_value=None)
    def test_unknown_requester_is_forbidden(self, _mock_profile):
        response = self.client.post(
            self.url,
            self._payload(requester_slack_id='U0UNKNOWN1'),
            format='json',
            HTTP_X_API_KEY='roo-test-key',
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(GenericHackathonAnnouncement.objects.filter(title='Lunch is served').exists())

    def test_published_announcement_appears_in_participant_list(self):
        """End-to-end: a Roo-posted announcement shows in the dashboard list."""
        create = self.client.post(
            self.url, self._payload(), format='json', HTTP_X_API_KEY='roo-test-key',
        )
        self.assertEqual(create.status_code, 201)

        # A participant loads the dashboard announcements list (session/JWT auth).
        viewer = APIClient()
        viewer.force_authenticate(user=self.participant)
        listing = viewer.get(self.url)

        self.assertEqual(listing.status_code, 200)
        posted = next((a for a in listing.data if a['title'] == 'Lunch is served'), None)
        self.assertIsNotNone(posted)
        self.assertEqual(posted['body'], 'Pizza in the atrium at 1pm.')
        self.assertEqual(posted['author']['name'], self.bot.full_name)
