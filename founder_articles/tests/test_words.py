"""Whatever a founder types or pastes, no word is lost and the saved text means the same everywhere."""
import random
import unittest

from founder_articles import inline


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
