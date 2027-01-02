"""The message with article ideas shows the same facts in the same plain words on every channel (no database)."""
from django.test import SimpleTestCase

from . import topic_choice_message as message

OPTION = {
    "keyword": "ai bookkeeping",
    "suggested_title": "How AI bookkeeping saves founders a day a month",
    "volume": 1240,
    "volume_display": "1.2K searches/mo",
    "difficulty": 64,
    "difficulty_source": "dataforseo_labs",
    "why_recommended": "Recommended because it sits in the Blue Ocean tier, it has an opportunity score of 78.0.",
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
    def test_an_option_of_the_search_reads_like_its_poster(self):
        card = message.card_from_topic(OPTION, rank=1, pick_url="https://pick.example.test/1")
        self.assertEqual(card.facts, ["1,240 searches a month", "Growing", "A lot of competition"])
        self.assertEqual(card.direction, "up")
        self.assertEqual(card.history_labels, ("Jun", "Jul", "Aug", "Sep", "Oct", "Nov"))
        self.assertEqual(card.chart_url, OPTION["chart_url"])

    def test_founder_candidate_uses_camel_case_and_shows_a_steady_trend(self):
        self.assertEqual(message.card_from_topic(CANDIDATE, rank=2, pick_url="").facts, ["880 searches a month", "Steady"])

    def test_missing_measurements_are_left_out_not_shown_as_zero(self):
        for topic in ({"keyword": "x"}, {"keyword": "x", "volume": 10, "volume_display": "Unavailable"},
                      {"keyword": "x", "volume": 10, "volume_status": "unavailable"}, {"keyword": "x", "volume": 0}):
            with self.subTest(topic):
                card = message.card_from_topic(topic, rank=1, pick_url="")
                self.assertEqual(card.facts, [])
                self.assertNotIn("searches", message.render_text([card], intro="Pick"))

    def test_unsafe_chart_urls_are_dropped(self):
        card = message.card_from_topic({**OPTION, "chart_url": "http://plain.example.test/c.png"}, rank=1, pick_url="")
        self.assertEqual(card.chart_url, "")

    def test_only_three_ideas_are_offered(self):
        cards = message.cards_from_topics([OPTION] * 5, lambda index, _topic: f"https://pick/{index}")
        self.assertEqual([card.pick_url for card in cards], ["https://pick/0", "https://pick/1", "https://pick/2"])


class RenderTests(SimpleTestCase):
    def setUp(self):
        self.cards = message.cards_from_topics([OPTION, CANDIDATE], lambda index, _topic: f"https://pick.example.test/{index}")

    def test_email_has_one_pick_button_per_idea_and_escapes_copy(self):
        cards = message.cards_from_topics([{**OPTION, "suggested_title": "<b>Bold</b>"}, CANDIDATE], lambda *_: "https://pick/0")
        body = message.render_email_html(cards, intro="Pick one")
        self.assertIn("&lt;b&gt;Bold&lt;/b&gt;", body)
        self.assertEqual((body.count("Write this one"), body.count("Roo’s pick")), (2, 1))
        self.assertIn('src="https://storage.example.test/chart.png"', body)
        self.assertNotIn("Roo’s pick", message.render_email_html(cards[:1], intro="One idea is no choice"))

    def test_email_draws_bars_when_no_chart_image_exists(self):
        body = message.render_email_html(self.cards[1:], intro="Pick one")
        self.assertEqual(body.count("border-radius:3px 3px 0 0"), 6)
        self.assertIn(">Nov</td>", body)

    def test_slack_blocks_carry_the_facts_chart_and_pick_buttons(self):
        blocks = message.render_slack_blocks(self.cards, intro="Pick one", header="Today’s article ideas")
        buttons = [block["accessory"]["url"] for block in blocks if "accessory" in block]
        self.assertEqual(buttons, ["https://pick.example.test/0", "https://pick.example.test/1"])
        self.assertEqual(blocks[3]["text"]["text"], "*1. How AI bookkeeping saves founders a day a month*\n"
                         "Roo’s pick. 1,240 searches a month. Growing. A lot of competition.")
        self.assertEqual([block["image_url"] for block in blocks if block["type"] == "image"], [OPTION["chart_url"]])

    def test_text_and_markdown_bodies(self):
        text = message.render_text(self.cards, intro="Pick one")
        self.assertIn("1. How AI bookkeeping saves founders a day a month\nRoo’s pick. 1,240 searches a month. Growing.", text)
        self.assertIn("880 searches a month. Steady.\nWrite this one: https://pick.example.test/1", text)
        self.assertTrue(text.endswith("Nothing is written until you pick one."))
        markdown = message.render_text(self.cards, intro="Pick one", markdown=True)
        self.assertIn("[Write this one](https://pick.example.test/0)", markdown)

    def test_no_channel_repeats_the_search_s_own_reasons(self):
        for body in (message.render_text(self.cards, intro=""), message.render_email_html(self.cards, intro=""),
                     str(message.render_slack_blocks(self.cards, intro="", header=""))):
            self.assertNotRegex(body, r"(?i)blue ocean|opportunity|recommended|/100|/mo|your topic")


class WordsTests(SimpleTestCase):
    """The words for how searches moved and how much competition there is, which the pages and the messages share."""

    def words(self, *months, **topic):
        from .topic_metrics import growth_words, topic_metric_payload
        history = [{"year": 2026, "month": 7 + index, "search_volume": value} for index, value in enumerate(months)]
        return (growth_words(topic_metric_payload({"monthly_searches": history, **topic})) or {}).get("text")

    def test_growth(self):
        for months, expected in (
                ((320, 320, 320, 390, 720, 880), "Doubled in six months"), ((100, 100, 100, 200, 200, 210), "Doubled in six months"),
                ((100, 100, 100, 300, 310, 320), "Tripled in six months"), ((100, 100, 100, 900, 900, 900), "More than tripled in six months"),
                ((100, 200), "Doubled"), ((0, 0, 0, 40, 50, 60), "Just taking off"), ((110, 110, 110, 170, 260, 170), "Growing"),
                ((500, 500, 500, 400, 300, 200), "Falling"), ((500, 500, 500, 510, 500, 490), "Steady"),
                ((10, 10, 10, 10, 20, 20), "Steady"), ((30,), None), ((), None)):
            with self.subTest(months):
                self.assertEqual(self.words(*months), expected)

    def test_competition(self):
        from .topic_metrics import competition_words
        self.assertEqual([(competition_words(value) or {}).get("text") for value in (0, 29, 30, 59, 60, 100, None)], [
            "Little competition", "Little competition", "Some competition", "Some competition", "A lot of competition",
            "A lot of competition", None])
