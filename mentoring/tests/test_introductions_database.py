"""Exercise the signed-in two-person journey and publication races in disposable Postgres."""
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from io import BytesIO
from pathlib import Path
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
import uuid

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate
from PIL import Image

from mentoring import introduction_service as intro, introduction_worker as worker
from mentoring.introduction_models import MentorIntroCleanup, MentorIntroState, MentorIntroVersion
from mentoring.models import MentorAvailabilityRule, MentorProfile, MentorSession
from roo.services import PointsService
from mentoring.service import MentoringError, MentoringService


@unittest.skipUnless(connection.vendor == 'postgresql', 'Intro state transitions require PostgreSQL locks')
@override_settings(MENTOR_BOOKING_ENABLED=True, MENTOR_INTRODUCTIONS_ENABLED=True)
class IntroductionDatabaseTests(TransactionTestCase):
    def setUp(self):
        user = get_user_model().objects
        self.mentor = user.create_user(email='mentor@intro.invalid', slack_id='UINTRO1')
        self.member = user.create_user(email='member@intro.invalid', slack_id='UINTRO2')
        self.profile = MentorProfile.objects.create(user=self.mentor, is_active=True)
        self.crop = {'x': 0, 'y': 0, 'width': 1, 'height': 1}
        self.guards = [
            patch.object(intro.store, 'upload_grant', side_effect=lambda v, expiry: {'version': str(v.pk)}),
            patch.object(intro.store, 'source_info', return_value=('34', 500, 'video/mp4')),
            patch.object(intro.store, 'sign', side_effect=lambda ref, exp: '/private/' + ref['key']),
            patch.object(intro.store, 'put', side_effect=lambda key, f, m: {'key': key, 'generation': '3'}),
        ]
        for guard in self.guards:
            guard.start()
            self.addCleanup(guard.stop)

    def start(self, rid=None):
        data = {'client_request_id': str(rid or uuid.uuid4()), 'content_type': 'video/mp4', 'size_bytes': 500}
        return uuid.UUID(intro.begin(self.mentor, data)['version'])

    def ready(self, vid, crop=True):
        intro.complete(self.mentor, vid, {'crop': self.crop} if crop else {})
        v = worker.claim()
        names = ['video', 'poster', 'preview'] if crop else ['framing']
        assets = {k: {'key': f'{intro.store.prefix(vid)}attempts/{v.claim}/{k}', 'generation': '7'} for k in names}
        self.assertTrue(worker.finish(v, (assets, 720, 1280, 2000)))

    def revision(self):
        return intro.owner_status(self.mentor)['revision']

    def publish(self, vid):
        intro.captions(self.mentor, vid, {'revision': self.revision(), 'silent': True})
        return intro.change(self.mentor, vid, {'revision': self.revision()}, 'publish')

    def test_reviewed_publish_and_replacement_survive_pausing_and_stale_reads(self):
        vid = self.start()
        self.ready(vid, crop=False)
        self.assertEqual(intro.owner_status(self.mentor)['draft']['state'], 'awaiting_framing')
        self.assertTrue(intro.owner_playback(self.mentor, vid)['framing_url'])
        with self.assertRaises(MentoringError):
            intro.owner_playback(self.member, vid)
        intro.edit_framing(self.mentor, vid, {'revision': self.revision(), 'crop': self.crop})
        self.ready(vid)
        with self.assertRaises(MentoringError):
            intro.change(self.mentor, vid, {'revision': self.revision()}, 'publish')
        cues = [{'start_ms': 0, 'end_ms': 1000, 'text': 'What I help with'}]
        intro.captions(self.mentor, vid, {'revision': self.revision(), 'language': 'en', 'cues': cues})
        first = intro.change(self.mentor, vid, {'revision': self.revision()}, 'publish')
        self.assertEqual(first['published']['version'], str(vid))
        self.assertIsNotNone(intro.member_playback(self.member, self.profile.pk, str(vid), False)['captions_url'])
        second = self.start()
        self.assertTrue(intro.posters(self.member, {'versions': [str(vid)]})['posters'])
        self.ready(second)
        self.publish(second)
        with self.assertRaises(MentoringError) as changed:
            intro.member_playback(self.member, self.profile.pk, str(vid), False)
        self.assertEqual(changed.exception.code, 'introduction_changed')
        with self.assertRaises(MentoringError):
            intro.captions(self.mentor, vid, {'revision': self.revision(), 'silent': True})
        self.profile.is_active = False
        self.profile.save()
        self.assertFalse(intro.posters(self.member, {'versions': [str(second)]})['posters'])
        self.assertFalse(MentorSession.objects.exists())

    def test_idempotent_intents_and_recovery_after_expired_claim(self):
        rid = uuid.uuid4()
        vid = self.start(rid)
        self.assertEqual(self.start(rid), vid)
        for _ in range(2):
            intro.complete(self.mentor, vid, {'crop': self.crop})
        old = worker.claim()
        MentorIntroVersion.objects.filter(pk=vid).update(lease_until=timezone.now()-timedelta(seconds=1))
        fresh = worker.claim()
        self.assertNotEqual(old.claim, fresh.claim)
        self.assertFalse(worker.finish(old, error='invalid_video'))
        self.assertTrue(worker.finish(fresh, error='invalid_video'))
        self.assertEqual(intro.owner_status(self.mentor)['draft']['error_code'], 'invalid_video')

    def test_account_cascade_preserves_durable_erasure_after_rows_disappear(self):
        vid = self.start()
        self.ready(vid)
        self.publish(vid)
        self.mentor.delete()
        self.assertFalse(MentorIntroState.objects.exists())
        self.assertFalse(MentorIntroVersion.objects.exists())
        self.assertTrue(MentorIntroCleanup.objects.filter(prefix=intro.store.prefix(vid)).exists())

    def test_two_tabs_cannot_remove_new_publication(self):
        first = self.start()
        self.ready(first)
        self.publish(first)
        second = self.start()
        self.ready(second)
        intro.captions(self.mentor, second, {'revision': self.revision(), 'silent': True})
        rev = self.revision()
        barrier = Barrier(2)
        def act(vid, operation):
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                intro.change(self.mentor, vid, {'revision': rev}, operation)
                return True
            except MentoringError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            actions = [pool.submit(act, first, 'remove'), pool.submit(act, second, 'publish')]
            self.assertEqual(sum(f.result(timeout=15) for f in actions), 1)
        status = intro.owner_status(self.mentor)
        if status['published']:
            self.assertEqual(status['published']['version'], str(second))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Requires FFmpeg and ffprobe')
    def test_recorded_video_to_member_booking_charges_roo_once(self):
        self.exercise_booking(approve=False)

    @unittest.skipUnless(shutil.which('whisper-cli') and Path(os.environ.get(
        'MENTOR_INTRO_WHISPER_MODEL', '/opt/whisper/base.bin')).is_file() and shutil.which('ffmpeg') and
        shutil.which('ffprobe'), 'Requires the mentor media worker tools and model')
    def test_spoken_approval_generates_captions_and_gif_and_member_books(self):
        self.exercise_booking(approve=True)

    def exercise_booking(self, approve):
        # The object store is local to the test. The views, DB, codecs, derivatives,
        # worker claims, session transitions and Roo ledger are exercised together.
        factory = APIRequestFactory()
        def call(actor, method, relative, data=None):
            path = '/api/v1/community-chat/' + relative
            match = resolve(path)
            req = getattr(factory, method)(path, data or {}, format='json')
            force_authenticate(req, user=actor)
            result = match.func(req, **match.kwargs)
            self.assertLess(result.status_code, 300, result.data)
            return result.data

        with TemporaryDirectory() as tmp:
            src = Path(tmp, 'recording.mp4')
            # The synthetic voice says "Bring your questions about pricing to our mentoring session."
            audio = ['-i', str(Path(__file__).parent / 'fixtures/mentor-pricing-intro.mp3'), '-shortest'] if approve else [
                '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '1']
            subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=90x160:r=12',
                            *audio, '-threads', '1',
                            '-c:v', 'libx264', '-c:a', 'aac', str(src)], timeout=20, check=True)
            data = src.read_bytes()
        owner = 'mentor/profile/introduction/'
        dest = {}
        def put(key, file, mime):
            dest[key] = file.read()
            return {'key': key, 'generation': '1'}
        def download(v, path):
            self.assertEqual(v.source_generation, '17')
            path.write_bytes(data)
        with patch.object(intro.store, 'source_info', return_value=('17', len(data), 'video/mp4')), \
             patch.object(intro.store, 'download_source', side_effect=download), \
             patch.object(intro.store, 'put', side_effect=put):
            intent = call(self.mentor, 'post', owner + 'uploads/', {
                'client_request_id': str(uuid.uuid4()), 'size_bytes': len(data), 'content_type': 'video/mp4'})
            vid = intent['version']
            call(self.mentor, 'post', owner + f'uploads/{vid}/complete/', {} if approve else {'crop': self.crop})
            self.assertTrue(worker.process_one())
            state = call(self.mentor, 'get', owner)
            self.assertIsNone(state['published'])
            if approve:
                self.assertEqual(state['draft']['state'], 'awaiting_framing')
                call(self.mentor, 'post', owner + vid + '/approve/', {'revision': state['revision']})
                self.assertTrue(worker.process_one())
                published = call(self.mentor, 'get', owner)['published']
                self.assertIn('pricing', ' '.join(c['text'] for c in published['captions']).lower())
                self.assertEqual(published['caption_language'], 'en')
            else:
                self.assertEqual(state['draft']['state'], 'ready_for_review', state['draft'])
                state = call(self.mentor, 'put', owner + vid + '/captions/', {
                    'revision': state['revision'], 'language': 'en',
                    'cues': [{'start_ms': 0, 'end_ms': 500, 'text': 'A tone plays'}]})
                call(self.mentor, 'post', owner + vid + '/publish/', {'revision': state['revision']})
            cards = call(self.member, 'get', 'mentors/')
            self.assertEqual(cards['mentors'][0]['introduction']['version'], vid)
            playback = call(self.member, 'get', f'mentors/{self.profile.pk}/introduction/playback/')
            blob = lambda key: dest[playback[key].removeprefix('/private/')]
            self.assertIn(b'ftyp', blob('video_url')[:24])
            with Image.open(BytesIO(blob('preview_url'))) as gif:
                self.assertEqual(gif.format, 'GIF')
                self.assertGreater(gif.n_frames, 1)
            self.assertIn(b'WEBVTT', blob('captions_url'))

        self.assertFalse(MentorSession.objects.exists())
        self.profile.session_minutes, self.profile.price_roo = 30, 40
        self.profile.timezone, self.profile.location_type = 'UTC', 'mlai_space'
        self.profile.save()
        starts = (timezone.now() + timedelta(days=4)).replace(hour=11, minute=0, second=0, microsecond=0)
        MentorAvailabilityRule.objects.create(mentor=self.profile, weekday=starts.weekday(), start_time=time(9), end_time=time(17))
        PointsService.award(user=self.member, delta=100, source='MANUAL', description='Synthetic media booking',
                            created_by_slack_id='UINTRO', idempotency_key='intro-flow-funds')
        request = {'mentor_id': self.profile.pk, 'starts_at': starts.isoformat(), 'expected_price': 40,
                   'client_request_id': str(uuid.uuid4()), 'brief': {'stage': 'Idea', 'struggle': 'Pricing', 'outcome': 'Plan'}}
        with patch('mentoring.conflicts.read', return_value=[]), patch.object(MentoringService, '_notify_safely'):
            first = call(self.member, 'post', 'mentor/sessions/', request)
            replay = call(self.member, 'post', 'mentor/sessions/', request)
            self.assertEqual(first['id'], replay['id'])
            self.assertEqual(PointsService.get_available_microroo(self.member), 100_000_000)
            call(self.mentor, 'post', f"mentor/sessions/{first['id']}/accept/")
            charged = MentorSession.objects.get()
            self.assertIsNotNone(charged.charge_ledger_entry_id)
            call(self.mentor, 'post', f"mentor/sessions/{first['id']}/accept/")
            self.assertEqual(MentorSession.objects.get().charge_ledger_entry_id, charged.charge_ledger_entry_id)
            self.assertEqual(PointsService.get_available_microroo(self.member), 60_000_000)

    def test_approval_survives_retry_and_cannot_publish_a_discarded_take(self):
        old = self.start()
        self.ready(old)
        self.publish(old)
        vid = self.start()
        self.ready(vid, crop=False)
        request = {'revision': self.revision(), 'position': .8}
        status = intro.change(self.mentor, vid, request, 'approve')
        self.assertTrue(status['draft']['approved'])
        self.assertEqual(intro.change(self.mentor, vid, request, 'approve'), status)
        self.assertEqual(status['published']['version'], str(old))
        job = worker.claim()
        self.assertTrue(worker.finish(job, error='media_processing_unavailable', retryable=True))
        MentorIntroVersion.objects.filter(pk=vid).update(next_attempt=timezone.now())
        retried = worker.claim()
        self.assertEqual(retried.state, 'approved_processing')
        intro.change(self.mentor, vid, {'revision': self.revision()}, 'discard')
        self.assertFalse(worker.finish(retried))
        self.assertEqual(intro.owner_status(self.mentor)['published']['version'], str(old))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Requires FFmpeg')
    def test_approval_publishes_portrait_and_gif_without_caption_form(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp, 'landscape.mp4')
            subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=12',
                            '-t', '1', '-c:v', 'libx264', str(path)], check=True, timeout=20)
            data = path.read_bytes()
        with patch.object(intro.store, 'source_info', return_value=('1', len(data), 'video/mp4')), \
             patch.object(intro.store, 'download_source', side_effect=lambda v, path: path.write_bytes(data)):
            vid = uuid.UUID(intro.begin(self.mentor, {'client_request_id': str(uuid.uuid4()),
                'size_bytes': len(data), 'content_type': 'video/mp4'})['version'])
            intro.complete(self.mentor, vid, {})
            self.assertTrue(worker.process_one())
            self.assertIsNone(intro.owner_status(self.mentor)['published'])
            self.assertTrue(intro.owner_playback(self.mentor, vid)['framing_url'])
            intro.change(self.mentor, vid, {'revision': self.revision()}, 'approve')
            self.assertTrue(worker.process_one())
            status = intro.owner_status(self.mentor)
            self.assertTrue(status['published']['silent'], status)
            self.assertIsNone(status['draft'])
            v = MentorIntroVersion.objects.get(pk=vid)
            self.assertEqual(v.crop, intro.centered_crop(320, 180))
            self.assertEqual(set(v.manifest), {'poster', 'preview', 'video'})
            self.assertTrue(intro.member_playback(self.member, self.profile.pk, str(vid), False)['video_url'])
            cue = {'start_ms': 100, 'end_ms': 420, 'text': 'Hello'}
            intro.captions(self.mentor, vid, {'revision': status['revision'], 'language': 'en', 'cues': [cue]})
            self.assertTrue(intro.member_playback(self.member, self.profile.pk, str(vid), False)['captions_url'])

    def test_chat_erasure_waits_for_verified_object_cleanup(self):
        vid = self.start()
        self.ready(vid)
        self.publish(vid)
        with transaction.atomic():
            self.assertFalse(worker.prepare_profile_erasure(self.mentor.pk))
        self.assertFalse(intro.posters(self.member, {'versions': [str(vid)]})['posters'])
        MentorIntroCleanup.objects.update(due=timezone.now())
        with patch.object(intro.store, 'cleanup_prefix'), patch.object(intro.store, 'has_objects', return_value=True):
            worker.clean_objects(20)
        self.assertEqual(MentorIntroVersion.objects.get(pk=vid).state, 'erasing')
        MentorIntroCleanup.objects.update(due=timezone.now())
        with patch.object(intro.store, 'cleanup_prefix'), patch.object(intro.store, 'has_objects', return_value=False):
            worker.clean_objects(20)
        with transaction.atomic():
            self.assertTrue(worker.prepare_profile_erasure(self.mentor.pk))
