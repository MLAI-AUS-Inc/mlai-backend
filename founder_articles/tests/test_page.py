"""The page an article is read and edited on."""
import gzip
import json
import re
import unittest

from founder_articles import look, package, page
from founder_articles.tests.sample import article, part

STATE = {"number": 3, "undo": True, "redo": False, "working": {}, "failed": {}, "key": "k"}


def site(html=None, **blocks):
    html = html or ('<html><head><style>.x{}</style><script>bad()</script><meta http-equiv="refresh" content="0;url=https://x.example"><base href="https://x.example"></head>'
                    "<body><header>Pawshare</header><h1 data-part=title data-at=text>%%MLAI:TITLE%%</h1>"
                    '<!--mlai:if main-picture--><img data-part="main-picture" src="%%MLAI:MAIN-PICTURE%%"><!--mlai:end-->'
                    '<nav><!--mlai:if contents--><a href="#%%MLAI:ANCHOR%%">%%MLAI:WORDS%%</a><!--mlai:end--></nav>'
                    '<div class="prose">%%MLAI:BODY%%</div></body></html>')
    return gzip.compress(json.dumps({"v": 1, "page": html, "blocks": blocks}).encode())


def plain(html):
    """Without handles, anchors and spacing between tags."""
    html = re.sub(r' (?:data-[a-z]+|id)="[^"]*"', "", html).replace(' class="language-js"', "").replace(" />", ">")
    return re.sub(r"\s*\n\s*", "", html.replace("<br>\n", "<br>").replace("\n</code>", "</code>"))


class PageTests(unittest.TestCase):
    def test_the_page_shows_exactly_what_the_website_will_get(self):
        document = article()
        self.assertEqual(plain(page.body_html(document, look.PLAIN)), plain(package.package(document, article_id="a")["body_html"]))

    def test_every_text_has_a_handle_that_names_its_part(self):
        body = page.body_html(article(), look.PLAIN)
        for handle in ('data-part="intro" data-kind="text" data-at="text"', 'data-at="items.3"', 'data-at="head.1"', 'data-at="rows.1.0"',
                       'data-at="question"', 'data-at="caption"'):
            self.assertIn(handle, body)
        self.assertRegex(body, r'<li data-part="bureau" data-kind="source"><a data-at="text" +href="https://bom.example/a_b">Bureau</a></li>')

    def test_words_from_the_article_can_never_become_code_or_markers(self):
        document = article(title="<script>alert(1)</script> %%MLAI:BODY%%", parts=[
            {"id": "aa", "kind": "text", "text": "\\<img src=x onerror=alert(1)\\> %%MLAI:TITLE%% </script><script>alert(2)</script>"},
            {"id": "bb", "kind": "button", "text": '"><script>3</script>', "link": 'https://x.example/"onmouseover="alert(4)'}])
        html = page.page(document, look=look.PLAIN, state=STATE, nonce="n0")
        self.assertEqual(len(re.findall(r"<script", html)), 2)
        self.assertEqual(re.findall(r"<script[^>]*>", html), ['<script type="application/json" id="mlai-start" nonce="n0">', '<script nonce="n0">'])
        self.assertNotRegex(html.split("<script")[0], r"<[^>]*\son\w+=")
        self.assertEqual(html.count("<!--mlai:body-->"), 1)

    def test_the_page_may_run_our_script_and_nothing_else(self):
        rules = page.rules("n0", ancestors="'self'")
        for rule in ("default-src 'none'", "script-src 'nonce-n0';", "connect-src 'none'", "form-action 'none'", "frame-src 'none'", "base-uri 'none'",
                     "sandbox allow-scripts"):
            self.assertIn(rule, rules)
        self.assertNotIn("allow-same-origin", rules)

    def test_an_answer_holds_only_what_changed(self):
        document = article()
        answer = page.answer(document, state=STATE, look=look.PLAIN, touched={"intro", "gone", "picture:shade", "about:title"})
        self.assertEqual(set(answer["parts"]), {"intro", "gone", "map"})
        self.assertIsNone(answer["parts"]["gone"])
        self.assertIn("body", page.answer(document, state=STATE, look=look.PLAIN, whole=True))


class LookTests(unittest.TestCase):
    def holds(self, words, html):
        """Like assertIn, without printing a whole page."""
        self.assertTrue(words in html, f"not on the page: {words}")

    def test_the_article_shows_in_the_look_of_the_website(self):
        saved = look.read(site(p='<p class="lead-4"%%MLAI:PART%%%%MLAI:AT%%>%%MLAI:WORDS%%</p>', strong='<strong class="b">%%MLAI:WORDS%%</strong>',
                               h2='<h2 class="t"%%MLAI:PART%%><a href="#%%MLAI:ANCHOR%%">#</a><span%%MLAI:AT%%>%%MLAI:WORDS%%</span></h2>'))
        self.assertTrue(saved.of_website)
        html = page.page(article(), look=saved, state=STATE, nonce="n0")
        self.holds("<header>Pawshare</header>", html)
        self.holds('<p class="lead-4" data-part="intro" data-kind="text" data-at="text">Councils plant <strong class="b">thousands</strong>', html)
        self.holds('<h2 class="t" data-part="why" data-kind="heading"><a href="#why-c">#</a><span data-at="text">Why C# #</span></h2>', html)
        self.holds('<nav><a href="#why-c">Why C# #</a><a href="#questions">Questions</a><a href="#sources">Sources</a></nav>', html)
        for gone in ("bad()", "http-equiv", "<base"):
            self.assertFalse(gone in html, gone)

    def test_a_missing_or_broken_look_never_stops_an_article(self):
        for saved in (None, b"", b"not gzip", gzip.compress(b"{"), gzip.compress(b'{"v":1}'), gzip.compress(b'[]'), site("<html>no place</html>"), b"x" * 9_000_000):
            self.assertFalse(look.read(saved).of_website)

    def test_an_example_that_could_swallow_the_page_is_not_used(self):
        for example in ("<p%%MLAI:PART%%%%MLAI:AT%%>%%MLAI:WORDS%%", "<p>%%MLAI:WORDS%%</p>", "<div><p%%MLAI:PART%%%%MLAI:AT%%>%%MLAI:WORDS%%</div></p>", 7):
            self.assertEqual(look.read(site(p=example)).blocks["p"], look.PLAIN_BLOCKS["p"])

    def test_no_main_picture_leaves_no_broken_picture(self):
        html = page.page(article(main_picture=""), look=look.read(site()), state=STATE, nonce="n")
        seen, waiting = re.subn(r"<template\b.*?</template>", "", html, flags=re.S), re.findall(r"<template\b.*?</template>", html, flags=re.S)
        self.assertFalse('data-part="main-picture"' in seen[0])
        self.assertTrue(any('data-part="main-picture"' in kept for kept in waiting), "the page keeps the place for one that is added")


if __name__ == "__main__":
    unittest.main()
