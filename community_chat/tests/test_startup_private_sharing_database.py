"""Private Pulse sharing: invited people, live groups and emailed guest links.

Database integration tests. Require explicit approval of migration founder_tools 0015.
"""
from datetime import timedelta
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.account_sessions import issue_account_session
from community_chat.models import CommunityChatEmailCodeChallenge
from founder_tools import update_viewers
from founder_tools.models import PulseShareDelivery, StartupUpdateViewer

BASE = '/api/v1/community-chat/startups/'
ORIGIN = 'https://chat.example'
SETTINGS = dict(COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=True, COMMUNITY_CHAT_ALLOWED_ORIGINS=[ORIGIN],
                PULSE_INVITE_MIN_LEVEL=10)


def signed_in(user):
    challenge = CommunityChatEmailCodeChallenge.objects.create(
        user=user, email_digest='a' * 64, code_digest='b' * 64,
        client_id='mlai-chat-web', installation_id=uuid.uuid4(), origin=ORIGIN,
        platform='web', device_name='Test browser', public_key='c' * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    client = APIClient()
    client.cookies['mlai_chat_access'] = issue_account_session(user, challenge).access_token
    client.credentials(HTTP_ORIGIN=ORIGIN)
    return client


def member(email, first='Reader', **fields):
    return get_user_model().objects.create_user(email=email, first_name=first, last_name='Tester',
                                                email_verified_at=timezone.now(), **fields)


@override_settings(**SETTINGS)
class PrivateSharingTests(TestCase):
    def setUp(self):
        # Rate limits are tested elsewhere; these tests make many requests as one user.
        cache.clear()
        throttles = patch('rest_framework.views.APIView.get_throttles', return_value=[])
        throttles.start()
        self.addCleanup(throttles.stop)
        self.founder = member('founder@example.invalid', first='Gisele')
        self.client = signed_in(self.founder)
        response = self.client.post(BASE + 'companies/', {'name': 'La Vie Test', 'createNew': True,
            'shortDescription': 'Clinics', 'audienceVisibility': 'just_me'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.company = response.data['id']
        update = self.client.post(BASE + 'updates/', {'companyId': self.company, 'month': 'March',
            'year': 2026, 'summary': 'Three new clinics signed.', 'saveMode': 'draft',
            'audienceVisibility': 'just_me'}, format='json').data['update']
        approved = self.client.post(BASE + f'updates/{update["id"]}/publish/', {
            'companyId': self.company, 'reviewed': True, 'revisionId': update['revisionId'],
            'revisionHash': update['revisionHash'], 'audienceVisibility': ['just_me'],
        }, format='json')
        self.assertEqual(approved.status_code, 200, approved.data)
        self.update_id = update['id']
        self.reader = member('reader@example.invalid')
        self.reader_client = signed_in(self.reader)

    def feed_ids(self, client=None):
        response = (client or self.reader_client).get(BASE + 'community/')
        self.assertEqual(response.status_code, 200, response.data)
        return [row['id'] for row in response.data['updates']]

    def make_mentor(self, user):
        from mentoring.models import MentorProfile
        return MentorProfile.objects.create(user=user, is_active=True)

    def set_level(self, user, level):
        from community_chat.volunteer import ladder
        from community_chat.volunteer.access import community_id
        from community_chat.volunteer.models import VolunteerMemberState
        VolunteerMemberState.objects.update_or_create(community=community_id(), user=user, defaults=dict(
            level=level, highest_level=level, level_policy=ladder.VERSION))

    def test_private_update_is_hidden_until_the_founder_invites_a_mentor(self):
        self.make_mentor(self.reader)
        self.assertEqual(self.feed_ids(), [])
        suggestions = self.client.get(BASE + 'viewers/suggestions/', {'companyId': self.company}).data
        self.assertEqual([row['personId'] for row in suggestions['mentors']], [self.reader.pk])
        self.assertNotIn('email', str(suggestions))
        panel = self.client.post(BASE + 'viewers/', {'companyId': self.company, 'personIds': [self.reader.pk]},
                                 format='json')
        self.assertEqual(panel.status_code, 200, panel.data)
        self.assertEqual(self.feed_ids(), [self.update_id])
        row = self.reader_client.get(BASE + 'community/').data['updates'][0]
        self.assertEqual(row['sharedWith'], 'you')
        self.assertFalse(row['commentsEnabled'])
        self.assertEqual(self.reader_client.get(BASE + f'community/{self.update_id}/').status_code, 200)
        self.client.delete(BASE + f'viewers/{panel.data["people"][0]["viewerId"]}/?companyId={self.company}')
        self.assertEqual(self.feed_ids(), [])
        self.assertEqual(self.reader_client.get(BASE + f'community/{self.update_id}/').status_code, 404)

    def test_people_not_offered_as_chips_cannot_be_added_by_id(self):
        response = self.client.post(BASE + 'viewers/', {'companyId': self.company, 'personIds': [self.reader.pk]},
                                    format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'invalid_person')

    def test_live_groups_follow_mentor_status_and_level_and_unknown_level_never_admits(self):
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'group': 'level'}, format='json')
        self.assertEqual(self.feed_ids(), [])  # no stored level
        self.set_level(self.reader, 9)
        self.assertEqual(self.feed_ids(), [])
        self.set_level(self.reader, 12)
        self.assertEqual(self.feed_ids(), [self.update_id])
        other = member('mentor@example.invalid')
        profile = self.make_mentor(other)
        other_client = signed_in(other)
        self.assertEqual(self.feed_ids(other_client), [])
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'group': 'mentors'}, format='json')
        self.assertEqual(self.feed_ids(other_client), [self.update_id])
        profile.is_active = False
        profile.save(update_fields=['is_active'])
        self.assertEqual(self.feed_ids(other_client), [])
        self.assertFalse(PulseShareDelivery.objects.filter(viewer__kind='group').exists())

    def test_email_invite_matching_a_member_reads_in_the_feed_without_revealing_the_account(self):
        response = self.client.post(BASE + 'viewers/', {'companyId': self.company,
                                    'emails': 'Reader@Example.invalid, someone@else.invalid'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(sorted(row['email'] for row in response.data['emails']),
                         ['reader@example.invalid', 'someone@else.invalid'])
        self.assertEqual(self.feed_ids(), [self.update_id])

    def test_guest_link_opens_without_an_account_and_stops_working_when_removed(self):
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'emails': 'guest@else.invalid',
                                             'note': 'Would love your eyes on pricing.'}, format='json')
        viewer = StartupUpdateViewer.objects.get(email='guest@else.invalid')
        self.assertTrue(PulseShareDelivery.objects.filter(viewer=viewer, key=f'invite:{viewer.pk}:1').exists())
        token = update_viewers.make_link_token(viewer, update_id=self.update_id)
        guest = APIClient()
        opened = guest.get(BASE + f'shared/{token}/')
        self.assertEqual(opened.status_code, 303)
        self.assertNotIn(token, opened['Location'])
        cookie = opened.cookies[update_viewers.COOKIE_NAME]
        self.assertTrue(cookie['httponly'])
        again = APIClient().get(BASE + f'shared/{token}/')  # a mail scanner opened it first
        self.assertEqual(again.status_code, 303)
        page = guest.get(opened['Location'])
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Three new clinics signed.')
        self.assertContains(page, 'Shared privately with g•••@else.invalid')
        self.assertEqual(page['Cache-Control'], 'no-store')
        viewer.refresh_from_db()
        self.assertIsNotNone(viewer.first_opened_at)
        self.client.delete(BASE + f'viewers/{viewer.pk}/?companyId={self.company}')
        self.assertEqual(guest.get(opened['Location']).status_code, 404)
        self.assertEqual(APIClient().get(BASE + f'shared/{token}/').status_code, 404)

    def test_new_private_update_emails_invited_people_once_and_never_groups(self):
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'emails': 'guest@else.invalid'}, format='json')
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'group': 'mentors'}, format='json')
        update = self.client.post(BASE + 'updates/', {'companyId': self.company, 'month': 'April',
            'year': 2026, 'summary': 'Pricing test.', 'saveMode': 'draft',
            'audienceVisibility': 'just_me'}, format='json').data['update']
        body = {'companyId': self.company, 'reviewed': True, 'revisionId': update['revisionId'],
                'revisionHash': update['revisionHash'], 'audienceVisibility': ['just_me']}
        self.assertEqual(self.client.post(BASE + f'updates/{update["id"]}/publish/', body, format='json').status_code, 200)
        self.client.post(BASE + f'updates/{update["id"]}/publish/', body, format='json')
        keys = list(PulseShareDelivery.objects.filter(update_id=update['id']).values_list('key', flat=True))
        self.assertEqual(len(keys), 1)
        self.assertTrue(keys[0].startswith('update:'))

    def test_expired_link_offers_a_new_link_to_the_invited_address_only(self):
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'emails': 'guest@else.invalid'}, format='json')
        viewer = StartupUpdateViewer.objects.get(email='guest@else.invalid')
        token = update_viewers.make_link_token(viewer)
        later = timezone.now() + timedelta(days=31)
        with patch.object(signing, 'time') as clock:
            clock.time.return_value = later.timestamp()
            page = APIClient().get(BASE + f'shared/{token}/')
        self.assertContains(page, 'This link has expired')
        self.assertContains(page, 'g•••@else.invalid')
        before = PulseShareDelivery.objects.filter(viewer=viewer).count()
        PulseShareDelivery.objects.filter(viewer=viewer).update(created_at=timezone.now() - timedelta(hours=1))
        APIClient().post(BASE + f'shared/renew/{token}/')
        self.assertEqual(PulseShareDelivery.objects.filter(viewer=viewer).count(), before + 1)

    def test_stop_link_needs_a_button_press(self):
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'emails': 'guest@else.invalid'}, format='json')
        viewer = StartupUpdateViewer.objects.get(email='guest@else.invalid')
        token = update_viewers.make_link_token(viewer)
        APIClient().get(BASE + f'shared/stop/{token}/')
        viewer.refresh_from_db()
        self.assertIsNone(viewer.emails_muted_at)
        APIClient().post(BASE + f'shared/stop/{token}/', {'scope': 'startup'})
        viewer.refresh_from_db()
        self.assertIsNotNone(viewer.emails_muted_at)
        APIClient().post(BASE + f'shared/stop/{token}/', {'scope': 'all'})
        self.assertTrue(update_viewers.suppressed('guest@else.invalid'))

    def test_only_publishers_manage_the_list(self):
        self.assertEqual(self.reader_client.get(BASE + 'viewers/', {'companyId': self.company}).status_code, 404)

    def test_email_limits(self):
        emails = ', '.join(f'g{n}@else.invalid' for n in range(21))
        response = self.client.post(BASE + 'viewers/', {'companyId': self.company, 'emails': emails}, format='json')
        self.assertEqual(response.status_code, 429)
        bad = self.client.post(BASE + 'viewers/', {'companyId': self.company, 'emails': 'not-an-email'}, format='json')
        self.assertEqual(bad.status_code, 400)

    def test_committee_readers_and_team_are_rechecked_for_existing_posts(self):
        from founder_tools.models import StartupMembership
        from roo.models import PointsAdmin
        from startup_updates.models import MonthlyUpdateDraft

        update = self.client.post(BASE + 'updates/', {'companyId': self.company, 'month': 'April',
            'year': 2026, 'summary': 'April pilot news.', 'saveMode': 'draft',
            'audienceVisibility': 'community'}, format='json').data['update']
        pk = update['id']
        published = self.client.post(BASE + f'updates/{pk}/publish/', {
            'companyId': self.company, 'reviewed': True, 'revisionId': update['revisionId'],
            'revisionHash': update['revisionHash'], 'audienceVisibility': ['community'],
        }, format='json')
        self.assertEqual(published.status_code, 200, published.data)
        organization_id = MonthlyUpdateDraft.objects.get(pk=pk).organization_id
        detail = BASE + f'community/{pk}/'
        page = BASE + f'community/startups/{organization_id}/'
        self.assertEqual(self.feed_ids(self.client), [pk])
        self.assertEqual(APIClient().get(BASE + f'public/{pk}/').status_code, 404)

        def allowed(expected):
            self.assertEqual(self.feed_ids(), [pk] if expected else [])
            response = self.reader_client.get(detail)
            self.assertEqual(response.status_code, 200 if expected else 404)
            self.assertEqual(self.reader_client.get(page).status_code, response.status_code)
            if expected:
                self.assertFalse(response.data['update']['commentsEnabled'])
                self.assertNotIn('evidenceSnapshot', response.data['update'])

        self.set_level(self.reader, 12)
        role = PointsAdmin.objects.create(user=self.reader, slack_user_id='U_COMMITTEE_TEST', role='admin')
        allowed(False)
        role.role = 'committee'
        role.save(update_fields=['role'])
        allowed(True)
        role.is_active = False
        role.save(update_fields=['is_active'])
        allowed(False)
        mentor = self.make_mentor(self.reader)
        allowed(True)
        mentor.is_active = False
        mentor.save(update_fields=['is_active'])
        allowed(False)
        teammate = StartupMembership.objects.create(company_id=self.company, user=self.reader,
                                                     source='creation', joined_at=timezone.now())
        allowed(True)
        teammate.removed_at = timezone.now()
        teammate.save(update_fields=['removed_at'])
        allowed(False)
        # A separate, deliberately selected Private audience still works.
        self.client.post(BASE + 'viewers/', {'companyId': self.company, 'group': 'level'}, format='json')
        self.assertEqual(self.feed_ids(), [self.update_id])
        self.assertEqual(self.reader_client.get(detail).status_code, 404)
