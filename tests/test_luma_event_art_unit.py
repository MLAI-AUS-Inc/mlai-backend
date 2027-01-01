"""Offline artwork verification. No credentials, calendar, storage or database needed."""

import unittest
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageChops

from integrations.services import luma_event_art as art

START = datetime(2027, 1, 14, 18, 15, tzinfo=ZoneInfo('Australia/Melbourne'))
COVER = 'https://images.lumacdn.com/api-uploads/aa/sample.jpg'
BANNER = 'https://images.lumacdn.com/api-uploads/bb/sample.gif'
SIGNED = 'https://bucket.s3.us-west-1.amazonaws.com/api-uploads/aa/sample.jpg?signature=fixture'


def _response(status=200, payload=None, chunks=()):
    response = MagicMock(status_code=status)
    response.__enter__.return_value = response
    response.json.return_value = payload
    response.iter_content.return_value = iter(chunks)
    return response


def _slot(file, upload=SIGNED):
    return _response(payload={"upload_url": upload, "file_url": file})


class EventArtTests(unittest.TestCase):
    def setUp(self):
        connection = patch.object(art.requests, "Session")
        self.session = connection.start().return_value.__enter__.return_value
        self.addCleanup(connection.stop)
        config = patch.object(art, "settings", SimpleNamespace(
            LUMA_AUSTRALIAN_AI_API_KEY="test-primary", LUMA_API_KEY="disallowed",
        ))
        config.start()
        self.addCleanup(config.stop)
        self.session.post.side_effect = [
            _slot(COVER), _slot(BANNER, SIGNED.replace('aa/sample.jpg', 'bb/sample.gif')),
        ]
        self.session.put.side_effect = [_response(), _response(204)]

    def prepare(self, **kwargs):
        return art.prepare_art(name="AI Builders Night", start=START, **kwargs)

    def test_default_art_is_matched_animated_and_no_key_leaks(self):
        self.assertEqual(self.prepare(), (COVER, BANNER))
        self.assertFalse(self.session.trust_env)
        self.session.get.assert_not_called()
        for i, kind in enumerate(("image/jpeg", "image/gif")):
            claim = self.session.post.call_args_list[i]
            self.assertEqual(claim.args, ("https://public-api.luma.com/v1/images/create-upload-url",))
            self.assertEqual(claim.kwargs["headers"], {"x-luma-api-key": "test-primary"})
            self.assertEqual(claim.kwargs["json"], {"content_type": kind})
            put = self.session.put.call_args_list[i]
            self.assertEqual(put.kwargs["headers"], {"Content-Type": kind})
            self.assertGreater(len(put.kwargs["data"]), 1_000)
            self.assertLess(len(put.kwargs["data"]), 1_000_000)
            for call in (claim, put):
                self.assertFalse(call.kwargs["allow_redirects"])
                self.assertIn("timeout", call.kwargs)
        cover, banner = [Image.open(BytesIO(c.kwargs["data"])) for c in self.session.put.call_args_list]
        self.assertEqual((cover.format, cover.size), ("JPEG", (1200, 1200)))
        self.assertEqual((banner.format, banner.size, banner.n_frames), ("GIF", (1600, 400), 12))
        self.assertEqual(banner.info["duration"], 110)
        self.assertEqual(banner.info["loop"], 0)
        still = banner.convert("RGB")
        banner.seek(6)
        change = ImageChops.difference(still, banner.convert("RGB")).getbbox()
        self.assertIsNotNone(change)
        self.assertGreater(change[0], 700)
        self.assertGreater(change[1], 200)
        self.assertLess(change[2], 1070)

    def test_uploaded_cover_used_without_cropping_or_regenerating(self):
        buf = BytesIO()
        Image.new("RGB", (510, 510), (164, 79, 103)).save(buf, format="PNG")
        self.session.get.return_value = _response(chunks=[buf.getvalue()])
        self.session.post.side_effect = [_slot(BANNER, SIGNED.replace("aa/sample.jpg", "bb/sample.gif"))]
        self.assertEqual(self.prepare(cover_url=COVER), (COVER, BANNER))
        self.session.get.assert_called_once_with(COVER, stream=True, allow_redirects=False, timeout=art._TIMEOUT)
        self.session.put.assert_called_once()
        banner = Image.open(BytesIO(self.session.put.call_args.kwargs["data"])).convert("RGB")
        self.assertEqual(banner.getpixel((1390, 200)), (164, 79, 103))
        red, green, blue = banner.getpixel((2, 2))
        self.assertGreater(red, blue)
        self.assertGreater(blue, green)

    def test_existing_assets_do_not_trigger_upload(self):
        self.session.get.side_effect = [
            _response(chunks=[art._cover("Events", START)]), _response(chunks=[art._banner(START)]),
        ]
        self.assertEqual(self.prepare(cover_url=COVER, banner_url=BANNER), (COVER, BANNER))
        self.assertEqual([call.args[0] for call in self.session.get.call_args_list], [COVER, BANNER])
        self.assertTrue(all("headers" not in call.kwargs for call in self.session.get.call_args_list))
        self.session.post.assert_not_called()
        self.session.put.assert_not_called()

    def test_incorrect_or_unavailable_artwork_stops_creation(self):
        square = art._cover("Events", START)
        for cover, banner in (
            (_response(404), _response()),
            (_response(chunks=[art._banner(START)]), _response()),
            (_response(chunks=[square]), _response(403)),
            (_response(chunks=[square]), _response(chunks=[square])),
        ):
            self.session.get.side_effect = [cover, banner]
            with self.assertRaises(art.ArtError):
                self.prepare(cover_url=COVER, banner_url=BANNER)
        self.session.post.assert_not_called()
        self.session.put.assert_not_called()

    def test_local_time_and_long_titles(self):
        self.assertEqual(art._date(START), "THU 14 JAN 2027")
        self.assertEqual(art._time(START), "6:15 PM AEDT")
        self.assertEqual(art._time(START.replace(month=7)), "6:15 PM AEST")
        self.assertEqual(" ".join(art._title("🚀 AI Night")[0]), "AI NIGHT")
        for title in ("A" * 180, "AI " * 60, "研究", "Voice Agents in Melbourne"):
            lines, font = art._title(title)
            self.assertTrue(lines)
            self.assertLessEqual(len(lines) * font.size * 1.21, 525)
            self.assertLessEqual(max(font.getlength(line) for line in lines), 1040)

    def test_rejects_non_luma_or_unsafe_markdown_assets_before_io(self):
        for invalid in (
            None, False, ["a"], "http://images.lumacdn.com/a.png", "https://127.0.0.1/a.gif",
            "https://images.lumacdn.com@evil.test/a.gif", "https://images.lumacdn.com.example/a.jpg",
            "https://images.lumacdn.com:8888/a.jpg", COVER + "?q=1", COVER + ")\n![](https://evil.test/a.gif",
            COVER + "#frag", COVER + "/../a.gif", COVER + "%0Afoo.gif", "https://images.lumacdn.com/a.svg",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(art.ArtError):
                self.prepare(cover_url=invalid)
        art.requests.Session.assert_not_called()

    def test_redirect_garbage_and_oversized_cover_fail_before_upload(self):
        for response in (_response(302), _response(chunks=[b"bad"]), _response(chunks=[b'a' * 1024] * 6200)):
            self.session.get.return_value = response
            with self.assertRaises(art.ArtError):
                self.prepare(cover_url=COVER)
        self.session.post.assert_not_called()
        self.session.put.assert_not_called()

    def test_unsafe_or_mismatched_storage_slots_rejected(self):
        for slot in (
            _response(302), _response(payload={}), _slot("https://example.org/sample.jpg"),
            _slot(COVER, SIGNED.replace("https", "http")), _slot(COVER, SIGNED.replace("bucket", "user@bucket")),
            _slot(COVER, SIGNED.replace(".com/", ".com.evil.test/")), _slot(COVER, SIGNED.replace("aa/", "cc/")),
            _slot(COVER, SIGNED.replace("bucket.s3.us-west-1.amazonaws.com", "localhost")),
            _slot(COVER, SIGNED.split("?")[0]),
        ):
            self.session.post.side_effect = [slot]
            with self.assertRaises(art.ArtError):
                art._upload(self.session, "synthetic", "image/jpeg", b"demo")
        self.session.put.assert_not_called()

    def test_no_fallback_to_legacy_key(self):
        art.settings.LUMA_AUSTRALIAN_AI_API_KEY = ""
        with self.assertRaises(art.ArtError):
            self.prepare()
        art.requests.Session.assert_not_called()

    def test_do_not_leak_provider_errors_or_retry_upload(self):
        self.session.put.side_effect = requests.exceptions.ReadTimeout(SIGNED)
        with self.assertRaises(art.ArtError) as raised:
            self.prepare()
        self.session.put.assert_called_once()
        self.assertNotIn("signature", str(raised.exception))
