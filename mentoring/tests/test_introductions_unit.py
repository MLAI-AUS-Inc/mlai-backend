"""Pure validation, media grants and flag/identity contracts."""
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.mentoring_introduction_views import IntroStatus, IntroUpload
from mentoring import introduction_service as intro, introduction_storage as store
from mentoring.service import MentoringError


class IntroductionContractTests(unittest.TestCase):
    def test_signed_upload_pins_size_type_and_first_generation(self):
        v = SimpleNamespace(id=uuid.uuid4(), size_bytes=3583, content_type='video/mp4')
        def sign(**params):
            self.assertEqual(params['headers'], {
                'x-goog-content-length-range': '3583,3583', 'x-goog-if-generation-match': '0'})
            # google-cloud-storage adds Host and Content-Type to its input dict.
            params['headers'].update({'Host': 'storage.googleapis.com', 'Content-Type': 'video/mp4'})
            return 'https://storage.googleapis.com/test'

        with patch.object(store, 'get_storage_bucket') as bucket:
            bucket.return_value.blob.return_value.generate_signed_url.side_effect = sign
            contract = store.upload_grant(v, timezone.now() + timedelta(minutes=5))
        self.assertEqual(contract['upload_headers'], {
            'Content-Type': 'video/mp4', 'x-goog-content-length-range': '3583,3583',
            'x-goog-if-generation-match': '0',
        })
        self.assertEqual(contract['upload_method'], 'PUT')

    def test_grants_always_point_to_exact_generation(self):
        with patch.object(store, 'get_storage_bucket') as bucket:
            store.sign({'key': 'owned', 'generation': '538261'}, timezone.now())
            self.assertEqual(bucket.return_value.blob.return_value.generate_signed_url.call_args.kwargs['generation'], '538261')

    def test_crop_coordinates_and_rotation_adjusted_aspect(self):
        crop = intro.validate_crop({'x': 0.3, 'y': 0, 'width': 0.31640625, 'height': 1})
        intro.validate_ratio(crop, 1920, 1080)
        for bad in ({**crop, 'height': float('nan')}, {**crop, 'width': True}, {**crop, 'x': 0.99}):
            with self.assertRaises(MentoringError):
                intro.validate_crop(bad)
        with self.assertRaises(MentoringError):
            intro.validate_ratio(crop, 1080, 1920)

    def test_timed_captions_are_plain_bounded_and_escaped(self):
        cue = {'start_ms': 0, 'end_ms': 999, 'text': '<i> hello & bye'}
        data = {'language': 'en-AU', 'cues': [cue]}
        cues, lang, silent = intro.validate_cues(data, 1000)
        self.assertIn(b'00:00:00.000 --> 00:00:00.999\n&lt;i&gt; hello &amp; bye', intro.vtt(cues))
        self.assertEqual((lang, silent), ('en-AU', False))
        for bad in ({**data, 'cues': [cue, cue]}, {**data, 'silent': True}, {**data, 'language': '<x>'}):
            with self.assertRaises(MentoringError):
                intro.validate_cues(bad, 1000)

    @override_settings(MENTOR_BOOKING_ENABLED=True, MENTOR_INTRODUCTIONS_ENABLED=False)
    def test_intro_switch_hides_endpoint(self):
        req = APIRequestFactory().get('/mentor/profile/introduction/')
        force_authenticate(req, user=SimpleNamespace(pk=42, is_authenticated=True))
        self.assertEqual(IntroStatus.as_view(throttle_classes=[])(req).status_code, 404)

    @override_settings(MENTOR_BOOKING_ENABLED=True, MENTOR_INTRODUCTIONS_ENABLED=True, MENTOR_INTRO_OWNER_IDS='8')
    def test_pilot_excludes_other_owners(self):
        req = APIRequestFactory().post('/x/', {}, format='json')
        force_authenticate(req, user=SimpleNamespace(pk=9, is_authenticated=True))
        with patch.object(intro, 'begin') as begin:
            self.assertEqual(IntroUpload.as_view(throttle_classes=[])(req).status_code, 404)
            begin.assert_not_called()

    @override_settings(MENTOR_BOOKING_ENABLED=True, MENTOR_INTRODUCTIONS_ENABLED=True)
    def test_audience_requires_authentication(self):
        response = IntroStatus.as_view(throttle_classes=[])(APIRequestFactory().get('/x/'))
        self.assertIn(response.status_code, (401, 403))
