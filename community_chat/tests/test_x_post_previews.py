import json
from unittest.mock import patch

from django.test import SimpleTestCase

from community_chat.link_previews import (
    LinkPreviewError,
    _fetch_link_preview_uncached,
    x_post_id,
)


def _embed(data):
    return ("https://cdn.syndication.twimg.com/", "application/json", json.dumps(data).encode())


class XPostPreviewTests(SimpleTestCase):
    def test_status_links_are_recognised(self):
        self.assertEqual(x_post_id("https://x.com/i/status/2128592070638231846"), "2128592070638231846")
        self.assertEqual(x_post_id("https://twitter.com/AnishDe10/status/123?s=20"), "123")
        self.assertEqual(x_post_id("https://www.x.com/jack/status/20/photo/1"), "20")
        self.assertEqual(x_post_id("https://x.com/jack"), "")
        self.assertEqual(x_post_id("https://example.com/jack/status/20"), "")

    def test_video_post_uses_author_text_and_poster(self):
        data = {
            "text": "AI is frying my brain.. https://t.co/AbC123",
            "user": {"name": "Jack⚡", "screen_name": "Jackoffical09"},
            "mediaDetails": [
                {"type": "video", "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg"}
            ],
        }
        with patch("community_chat.link_previews._fetch_limited", return_value=_embed(data)), patch(
            "community_chat.link_previews._validated_public_url", side_effect=lambda url: url
        ):
            preview = _fetch_link_preview_uncached("https://x.com/i/status/2128592070638231846")
        self.assertEqual(preview.title, "Jack⚡ (@Jackoffical09) on X")
        self.assertEqual(preview.description, "AI is frying my brain..")
        self.assertEqual(preview.site_name, "X (formerly Twitter)")
        self.assertEqual(preview.image_url, "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg")
        self.assertEqual(preview.href, "https://x.com/i/status/2128592070638231846")

    def test_text_only_post_has_no_image(self):
        data = {"text": "Always put a comma in your password.", "user": {"name": "Anish De", "screen_name": "AnishDe10"}}
        with patch("community_chat.link_previews._fetch_limited", return_value=_embed(data)):
            preview = _fetch_link_preview_uncached("https://x.com/AnishDe10/status/1")
        self.assertEqual(preview.title, "Anish De (@AnishDe10) on X")
        self.assertEqual(preview.image_url, "")

    def test_unavailable_embed_data_falls_back_to_the_page(self):
        page = ("https://x.com/i/status/1", "text/html", b"<html><head><title>X</title></head></html>")
        with patch(
            "community_chat.link_previews._fetch_limited",
            side_effect=[LinkPreviewError("down"), page],
        ):
            preview = _fetch_link_preview_uncached("https://x.com/i/status/1")
        self.assertEqual(preview.title, "X")
