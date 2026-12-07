"""The shared topic-choice message renders the same facts on every channel (no database)."""
from django.test import SimpleTestCase

from . import topic_choice_message as message

OPTION = {
    "keyword": "ai bookkeeping",
    "suggested_title": "How AI bookkeeping saves founders a day a month",
    "volume": 1240,
    "difficulty": 64,
    "difficulty_source": "dataforseo_labs",
    "why_recommended": "Searches are climbing and few answers are written for founders.",
    "monthly_searches": [
        {"year": 2026, "month": month, "search_volume": volume}
        for month, volume in zip(range(6, 12), (400, 500, 650, 800, 1000, 1240))
    ],
    "chart_url": "https://storage.example.test/chart.png",
}
CANDIDATE = {
    "id": "topic:abc", "keyword": "startup grants", "title": "Startup grants in Victoria",
    "volumeDisplay": "880", "whyRecommended": "Steady demand.",
    "monthlySearches": [{"year": 2026, "month": month, "search_volume": 880} for month in range(6, 12)],
}


class TopicCardTests(SimpleTestCase):
    def test_content_factory_option_normalises_trend_volume_and_difficulty(self):
        card = message.card_from_topic(OPTION, rank=1, pick_url="https://pick.example.test/1")
        self.assertEqual(card.trend_status, "rising")
        self.assertEqual(card.trend_label, "Rising ↑ +96%")
        self.assertEqual(card.volume_label, "1.2k searches a month")
        self.assertEqual(card.difficulty_label, "Hard to rank (64/100)")
        self.assertEqual(card.sparkline, "▁▂▃▄▆█")
        self.assertEqual(card.history_labels, ("Jun", "Jul", "Aug", "Sep", "Oct", "Nov"))
        self.assertEqual(card.chart_url, OPTION["chart_url"])

    def test_founder_candidate_uses_camel_case_and_shows_a_steady_trend(self):
        card = message.card_from_topic(CANDIDATE, rank=2, pick_url="")
        self.assertEqual(card.trend_label, "Steady → +0%")
        self.assertEqual(card.volume_label, "880 searches a month")
        self.assertEqual(card.difficulty_label, "")

    def test_missing_measurements_are_left_out_not_shown_as_zero(self):
        card = message.card_from_topic({"keyword": "x"}, rank=1, pick_url="")
        self.assertEqual((card.trend_label, card.volume_label, card.difficulty_label, card.sparkline), ("", "", "", ""))
        self.assertNotIn("0 searches", message.render_text([card], intro="Pick"))

    def test_unsafe_chart_urls_are_dropped(self):
        card = message.card_from_topic({**OPTION, "chart_url": "http://plain.example.test/c.png"}, rank=1, pick_url="")
        self.assertEqual(card.chart_url, "")

    def test_only_three_topics_are_offered(self):
        cards = message.cards_from_topics([OPTION] * 5, lambda index, _topic: f"https://pick/{index}")
        self.assertEqual([card.pick_url for card in cards], ["https://pick/0", "https://pick/1", "https://pick/2"])


class RenderTests(SimpleTestCase):
    def setUp(self):
        self.cards = message.cards_from_topics([OPTION, CANDIDATE], lambda index, _topic: f"https://pick.example.test/{index}")

    def test_email_has_one_pick_button_per_topic_and_escapes_copy(self):
        cards = message.cards_from_topics([{**OPTION, "suggested_title": "<b>Bold</b>"}], lambda *_: "https://pick/0")
        body = message.render_email_html(cards, intro="Pick one")
        self.assertIn("&lt;b&gt;Bold&lt;/b&gt;", body)
        self.assertEqual(body.count("Write this one"), 1)
        self.assertIn('src="https://storage.example.test/chart.png"', body)
        self.assertIn("OUR PICK", body)

    def test_email_draws_bars_when_no_chart_image_exists(self):
        body = message.render_email_html(self.cards[1:], intro="Pick one")
        self.assertEqual(body.count("border-radius:3px 3px 0 0"), 6)
        self.assertIn(">Nov</td>", body)

    def test_slack_blocks_carry_trend_fields_chart_and_pick_buttons(self):
        blocks = message.render_slack_blocks(self.cards, intro="Pick one")
        buttons = [block["accessory"]["url"] for block in blocks if "accessory" in block]
        self.assertEqual(buttons, ["https://pick.example.test/0", "https://pick.example.test/1"])
        fields = [field["text"] for block in blocks for field in block.get("fields", [])]
        self.assertIn("*Trend*\n▁▂▃▄▆█ Rising ↑ +96%", fields)
        self.assertIn("*Difficulty*\nHard to rank (64/100)", fields)
        self.assertEqual([block["image_url"] for block in blocks if block["type"] == "image"], [OPTION["chart_url"]])

    def test_text_and_markdown_bodies(self):
        text = message.render_text(self.cards, intro="Pick one")
        self.assertIn("1. How AI bookkeeping saves founders a day a month", text)
        self.assertIn("Pick 2: https://pick.example.test/1", text)
        markdown = message.render_text(self.cards, intro="Pick one", markdown=True)
        self.assertIn("[Write this one](https://pick.example.test/0)", markdown)


class ScreenshotTests(SimpleTestCase):
    def test_first_https_preview_screenshot_wins_from_any_result_surface(self):
        result = {"result": {"preview_screenshot_urls": ["javascript:x", "https://shots.example.test/a.png"]}}
        self.assertEqual(message.article_screenshot_url(result), "https://shots.example.test/a.png")
        self.assertEqual(message.article_screenshot_url({}), "")
        self.assertEqual(message.article_screenshot_url(None), "")

    def test_screenshot_html_links_to_the_draft(self):
        body = message.screenshot_email_html("https://shots.example.test/a.png", title="My <post>", link="https://chat/x")
        self.assertIn('href="https://chat/x"', body)
        self.assertIn("Screenshot of My &lt;post&gt;", body)
        self.assertEqual(message.screenshot_email_html("http://insecure/a.png", title="x"), "")
