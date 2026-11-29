"""Verify published ranks, founder privacy and actual booking-price compatibility."""
from datetime import timedelta
import uuid

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from community_chat.volunteer.models import VolunteerMemberState, VolunteerSourceReceipt
from community_chat.volunteer.profile_progression import public_position
from mentoring.directory_stats import directory_statistics
from mentoring.models import MentorProfile, MentorSession, MentorSessionFeedback
from mentoring.service import MentoringError, MentoringService


@override_settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY='mentor-stats',
                   COMMUNITY_CHAT_VOLUNTEER_ENABLED=True, COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=True,
                   COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True)
class MentorDirectoryStatsTests(TestCase):
    def user(self, key):
        return get_user_model().objects.create_user(email=f'{key}@mentoring.invalid', slack_id=f'USTAT{key.upper()}')

    def setUp(self):
        self.mentor = self.user('mentor')
        self.profile = MentorProfile.objects.create(user=self.mentor, is_active=True, price_roo=35, session_minutes=45)
        self.founders = [self.user(f'founder{i}') for i in range(4)]
        self.now = timezone.now()
        self.slot = 0

    def feedback(self, who, score, status='completed', suspicious=False, respondent=None):
        self.slot += 1
        start = self.now - timedelta(days=self.slot)
        session = MentorSession.objects.create(
            mentor=self.profile, founder=who, status=status, starts_at=start, ends_at=start+timedelta(minutes=45),
            price_roo=35, location_type='video', client_request_id=uuid.uuid4(),
            requested_at=start-timedelta(days=1), expires_at=start, brief_answers=[])
        MentorSessionFeedback.objects.create(session=session, respondent=respondent or who, token_expires_at=self.now,
                                            rating=score, suspect_scanner=suspicious, rated_at=self.now, comment='private')
        return session

    def test_ratings_exclude_ineligible_answers_and_small_or_repeated_groups(self):
        a, b, c, other = self.founders
        stats = directory_statistics([self.profile])[self.profile.pk]
        self.assertEqual((stats['completed_sessions'], stats['rated_sessions'], stats['rating_average']), (0, 0, None))
        self.feedback(a, 'happy')
        self.feedback(a, 'happy')
        self.feedback(b, 'neutral')
        self.feedback(c, 'no_show')
        self.feedback(c, 'sad', suspicious=True)
        self.feedback(c, 'sad', respondent=other)
        self.feedback(c, 'sad', status='cancelled')
        self.feedback(c, 'sad', status='accepted')
        hidden = MentoringService.list_mentors(other)[0]
        self.assertEqual((hidden['completed_sessions'], hidden['rated_sessions'], hidden['rating_average']), (6, None, None))
        current = self.feedback(c, 'sad')
        stats = MentoringService.get_profile(self.mentor)
        self.assertEqual((stats['completed_sessions'], stats['rated_sessions'], stats['rating_average']), (7, 4, 2.3))
        MentorSessionFeedback.objects.filter(session=current).update(rating='happy')
        data = MentoringService.list_mentors(other)[0]
        self.assertEqual((data['rated_sessions'], data['rating_average']), (4, 2.8))
        self.assertNotIn('comment', data)
        self.assertNotIn('rating_history', data)

    def test_published_rank_matches_public_ladder_with_bounded_directory_queries(self):
        profiles = [self.profile] + [
            MentorProfile.objects.create(user=self.user(f'mentor{i}'), is_active=True) for i in range(7)]
        for i, profile in enumerate(profiles):
            VolunteerMemberState.objects.create(community='mentor-stats', user=profile.user,
                                                historical_microroo=617_000_000 if i != 2 else None)
            if i != 1:
                VolunteerSourceReceipt.objects.create(
                    community='mentor-stats', actor=profile.user, origin='volunteer_badges', kind='profile_publication',
                    status='published', source_key=f'rank-{profile.pk}', occurred_at=self.now)
        with CaptureQueriesContext(connection) as queries:
            rows = directory_statistics(profiles)
        self.assertLessEqual(len(queries), 6)
        authoritative = public_position(617_000_000)
        self.assertEqual(rows[self.profile.pk]['level'], authoritative['level'])
        self.assertEqual(rows[self.profile.pk]['rank_name'], authoritative['rank']['name'])
        for p in profiles[1:3]:
            self.assertIsNone(rows[p.pk]['level'])
            self.assertIsNone(rows[p.pk]['rank_name'])

    def test_legacy_price_can_be_retained_but_new_prices_and_session_terms_are_independent(self):
        booked = self.feedback(self.founders[0], 'neutral')
        kept = MentoringService.update_profile(self.mentor, {'bio': 'New bio', 'price_roo': 35})
        self.assertEqual((kept['price_roo'], kept['session_minutes']), (35, 45))
        self.assertEqual(kept['price_options_roo'], [10, 20, 30, 50, 80, 130])
        with self.assertRaises(MentoringError):
            MentoringService.update_profile(self.mentor, {'price_roo': 40})
        changed = MentoringService.update_profile(self.mentor, {'price_roo': 80})
        self.assertEqual((changed['price_roo'], changed['session_minutes']), (80, 45))
        with self.assertRaises(MentoringError):
            MentoringService.update_profile(self.mentor, {'price_roo': 35})
        booked.refresh_from_db()
        self.assertEqual(booked.price_roo, 35)
