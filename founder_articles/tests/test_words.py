"""Whatever a founder types or pastes, no word is lost and the saved text means the same everywhere."""
import random
import unittest

from founder_articles import inline
from founder_articles.edits import html_code
from founder_articles.tests.sample import covered


def flat(text):
    return " ".join(text.split())


class WordsTests(unittest.TestCase):
    def test_formatting_goes_in_and_out(self):
        for html, saved in (
                ("Plain words.", "Plain words."),
                ("<b>Bold</b> and <i>italic</i> and <code>a|b</code>", "**Bold** and *italic* and `a|b`"),
                ('See <a href="https://a.example/x_(y)">this <strong>page</strong></a>.', "See [this **page**](https://a.example/x_%28y%29)."),
                ("One<br>two", "One  \ntwo"), ("<div>One</div><div>two</div>", "One  \ntwo"),
                ("&nbsp;Two&nbsp; spaces ", "Two spaces"),
                ("Visit https://mlai.example/a now", "Visit [https://mlai.example/a](https://mlai.example/a) now")):
            with self.subTest(html=html):
                self.assertEqual(inline.from_html(html), saved)
                self.assertEqual(inline.from_html(inline.to_html(saved)), saved)

    def test_an_address_that_was_covered_on_the_way_to_the_page_comes_back(self):
        for html in ("Write to ada@trees.example before Friday.", "<b>ada+shop@trees.example</b> or o'neil@trees.example",
                     'Write to <a href="mailto:ada@trees.example">ada@trees.example</a>.',
                     '<a href="mailto:ada@trees.example?subject=Trees%20&amp;%20you">Write to <i>us</i></a> or call.'):
            for space in ("&nbsp;", "&#160;", " ", "\u00a0"):
                with self.subTest(html=html, space=space):
                    page = covered(html, space=space)
                    self.assertTrue("@" not in page and "/cdn-cgi/" in page, page)
                    self.assertEqual(inline.from_html(page), inline.from_html(html))
        self.assertEqual(html_code(covered("to = 'ada@trees.example'<br>cc = None")), "to = 'ada@trees.example'\ncc = None")
        self.assertEqual(inline.from_html(covered("ada@trees.example").replace("protected]", "protected] and Bob")), "ada@trees.example and Bob")
        self.assertEqual(inline.from_html('<a href="https://shop.example/cdn-cgi/l/email-protection#5a3b1a3874393537">Us</a>'), "[Us](mailto:a@b.com)")

    def test_a_cover_that_is_no_address_does_no_harm(self):
        for html in ('<a data-cfemail="5">x</a>', '<a data-cfemail="5a">[email&nbsp;protected]</a>', '<a href="/cdn-cgi/l/email-protection#5a5">x</a>',
                     f'<a data-cfemail="{bytes([1, *(byte ^ 1 for byte in b"<script>alert(1)</script>")]).hex()}">[email protected]</a>'):
            with self.subTest(html=html):
                self.assertNotIn("<script", inline.to_html(inline.from_html(html)))

    def test_characters_that_mean_something_in_markdown_stay_characters(self):
        for words in ("5 * 3 * 2", "snake_case_name", "# not a heading", "- not a list", "1. not a list", "2026.", "> no quote", "a [b](c)",
                      "`tick", "<b>typed</b>", "&amp; typed", "| bar |", "import things from here", "export it", "---", "~~struck~~", "{x}", "\\"):
            with self.subTest(words=words):
                saved = inline.from_plain(words)
                self.assertEqual(inline.words(saved), words)
                self.assertEqual(inline.tidy(saved), saved)

    def test_nothing_that_runs_or_hides_gets_in(self):
        for html, words in (('Hi<script>alert(1)</script><style>p{}</style>', "Hi"), ('<img src=x onerror=alert(1)>Hi', "Hi"),
                            ('<a href="javascript:alert(1)">Hi</a>', "Hi"), ('<a href="data:text/html,x">Hi</a>', "Hi"),
                            ('<a href=" jAvascript:alert(1)">Hi</a>', "Hi"), ('<iframe src="https://x.example"></iframe>Hi', "Hi")):
            with self.subTest(html=html):
                self.assertEqual(inline.from_html(html), words)

    def test_random_words_and_formatting_never_lose_a_word(self):
        random_ = random.Random(23)
        pieces = ["word", "two words", "*", "_", "`", "[", "]", "(", ")", "<", ">", "&", "&amp;", "|", "\\", "#", "-", "1.", "!", " ", "  ",
                  "https://a.example/b", "\u00a0", "é", "\"", "'", "~", "=", "+", ".", "a_b"]
        marks = [("<b>", "</b>"), ("<i>", "</i>"), ("<code>", "</code>"), ('<a href="https://a.example/?q=1&amp;r=(2)">', "</a>"), ("", "")]
        for _ in range(1500):
            html, words = "", ""
            for _ in range(random_.randint(1, 7)):
                before, after = random_.choice(marks)
                text = "".join(random_.choice(pieces) for _ in range(random_.randint(1, 4)))
                html += before + text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + after
                words += text
            saved = inline.from_html(html)
            self.assertEqual(flat(inline.words(saved)), flat(words.replace("\u00a0", " ")), html)
            self.assertEqual(inline.tidy(saved), saved, html)


if __name__ == "__main__":
    unittest.main()
