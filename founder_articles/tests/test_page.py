"""The page an article is read and edited on."""
import gzip
import json
import re
import unittest

from founder_articles import look, package, page
from founder_articles.tests.sample import STORE, article, without_pictures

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


def made(part_id, kind, **more):
    return {"id": part_id, "kind": kind, **more}


def without_marks(html):
    return re.sub(r"<!--mlai:[a-z -]+-->", "", html)


class PageTests(unittest.TestCase):
    def test_the_page_shows_exactly_what_the_website_will_get(self):
        document = article()
        self.assertEqual(plain(page.body_html(document, look.PLAIN)), plain(package.package(document, article_id="a")["body_html"]))

    def test_a_missing_picture_has_a_place_that_can_be_seen_and_chosen(self):
        document = without_pictures()
        for saved in (look.PLAIN, look.read(site())):
            html = re.sub(r"<template\b.*?</template>", "", page.page(document, look=saved, state=STATE, nonce="n"), flags=re.S)
            self.assertEqual(len(re.findall(r'<img [^>]*src="data:image/svg\+xml;base64,', html)), 2)
            self.assertNotRegex(html, r'<img [^>]*src=""')
        answer = page.answer(document, state=STATE, look=look.PLAIN, touched={"about:main_picture"})
        self.assertTrue(answer["around"]["main-picture.url"].startswith("data:image/svg+xml;base64,"))
        self.assertEqual({part: about["made"] for part, about in page.details(document)["pictures"].items()}, {"main-picture": False, "map": False})
        self.assertEqual({about["made"] for about in page.details(article())["pictures"].values()}, {True})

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

    def test_the_page_has_an_empty_part_of_every_kind_that_can_be_pasted(self):
        html = page.page(article(), look=look.PLAIN, state=STATE, nonce="n0")
        fresh = json.loads(html.split('id="mlai-start" nonce="n0">')[1].split("</script>")[0])["fresh"]
        begins = {"text": "<p", "heading": "<h2", "heading-3": "<h3", "heading-4": "<h4", "list": "<ul", "numbered": "<ol", "quote": "<blockquote", "table": "<table"}
        self.assertEqual({name: fresh[name][:len(tag)] for name, tag in begins.items()}, begins)
        for name in begins:
            self.assertIn('data-part="p-new" data-kind="' + {"heading-3": "heading", "heading-4": "heading", "numbered": "list"}.get(name, name), fresh[name])
        self.assertEqual(re.findall(r'data-at="([^"]*)"', fresh["table"]), ["head.0", "head.1", "rows.0.0", "rows.0.1", "rows.1.0", "rows.1.1"])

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
        html = without_marks(page.page(article(), look=saved, state=STATE, nonce="n0"))
        self.holds("<header>Pawshare</header>", html)
        self.holds('<p class="lead-4" data-part="intro" data-kind="text" data-at="text">Councils plant <strong class="b">thousands</strong>', html)
        self.holds('<h2 class="t" data-part="why" data-kind="heading"><a href="#why-c">#</a><span data-at="text">Why C# #</span></h2>', html)
        self.holds('<nav><a href="#why-c">Why C# #</a><a href="#questions">Questions</a><a href="#sources">Sources</a></nav>', html)
        for gone in ("bad()", "http-equiv", "<base"):
            self.assertFalse(gone in html, gone)

    def around(self, inside, document):
        """What a website with this around the article shows for it."""
        html = page.page(document, look=look.read(site(f"<body>[[{inside}]]%%MLAI:TITLE%%%%MLAI:BODY%%</body>")), state=STATE, nonce="n0")
        return without_marks(html.split("[[")[1].split("]]")[0])

    def test_a_list_of_contents_has_the_smaller_headings_under_the_larger_ones(self):
        inside = ('<ol><!--mlai:if contents--><li>%%MLAI:COUNT%%. <a href="#%%MLAI:ANCHOR%%">%%MLAI:WORDS%%</a><!--mlai:if contents-list--><ul>'
                  '<!--mlai:if contents-small--><li>%%MLAI:WORDS%%</li><!--mlai:end--></ul><!--mlai:end--></li><!--mlai:end--></ol>')
        document = article(parts=[made("aa", "heading", level=3, text="Before the first"), made("bb", "heading", level=2, text="Soil"), made("cc", "heading", level=3, text="Clay"),
                                  made("dd", "question", question="Sand?", items=["No."]), made("ee", "heading", level=2, text="Water %%MLAI:COUNT%%")])
        self.assertEqual(self.around(inside, document), '<ol><li>1. <a href="#soil">Soil</a><ul><li>Clay</li><li>Sand?</li></ul></li>'
                                                        '<li>2. <a href="#water-mlai-count">Water %&#37;MLAI:COUNT%%</a></li></ol>')
        # After an edit the page gets the new list, for each place that has one.
        saved = look.read(site(f"<body>{inside}{inside}%%MLAI:TITLE%%%%MLAI:BODY%%</body>"))
        lists = page.answer(document, state=STATE, look=saved, touched={"cc"})["contents"]
        self.assertEqual([len(lists), lists[0] == lists[1], "<li>Clay</li>" in lists[0]], [2, True, True])
        self.assertNotIn("contents", page.answer(document, state=STATE, look=look.PLAIN, touched={"cc"}))

    def test_topics_stand_in_a_row_with_what_the_website_puts_between_them(self):
        inside = ('<!--mlai:if topic--><p>In <!--mlai:if topics--><a>%%MLAI:TOPIC%%</a><!--mlai:if topics-more-->, <!--mlai:end--><!--mlai:end--></p><!--mlai:end-->'
                  '<!--mlai:if topic--><b>%%MLAI:TOPIC%%</b><!--mlai:end-->')
        self.assertEqual(self.around(inside, article(topics=["Trees", "Soil & water"])), "<p>In <a>Trees</a>, <a>Soil &amp; water</a></p><b>Trees</b>")
        self.assertEqual(self.around(inside, article(topics=["Trees"])), "<p>In <a>Trees</a></p><b>Trees</b>")
        self.assertEqual(self.around(inside, article(topics=[])), "")

    def test_reading_time_follows_the_pace_of_the_website(self):
        document = article(parts=[made("aa", "text", text="word " * 380), made("bb", "table", head=["one", "two"], rows=[["three", "four"]] * 9)])
        self.assertEqual(self.around("%%MLAI:MINUTES-200%% %%MLAI:MINUTES-150%% %%MLAI:MINUTES-00%%", document), "2 3 ")
        self.assertEqual(self.around("%%MLAI:MINUTES-300%%", article(parts=[made("aa", "text", text="Short.")])), "1")

    def test_an_author_without_a_picture_has_initials_where_the_website_shows_them(self):
        inside = '<!--mlai:if author--><i>%%MLAI:AUTHOR-INITIALS%%</i><!--mlai:if author-picture--><img src="%%MLAI:AUTHOR-PICTURE%%"><!--mlai:end--><!--mlai:end-->'
        self.assertEqual(self.around(inside, article(author={"name": "Amara O'Neill"})), "<i>AO</i>")

    def test_an_emptied_name_of_the_author_keeps_its_place_and_nothing_else_does(self):
        inside = ('By <!--mlai:if author--><b data-part="author" data-at="name">%%MLAI:AUTHOR-NAME%%</b>'
                  '<!--mlai:if author-role--><i data-part="author" data-at="role">%%MLAI:AUTHOR-ROLE%%</i><!--mlai:end--><!--mlai:end-->')
        self.assertEqual(self.around(inside, article(author={"name": "Amara", "role": "Founder"})),
                         'By <b data-part="author" data-at="name">Amara</b><i data-part="author" data-at="role">Founder</i>')
        self.assertEqual(self.around(inside, article(author={"name": "", "role": ""})), 'By <b data-part="author" data-at="name"></b>')

    def test_a_picture_and_its_words_stay_together_where_the_website_keeps_them_together(self):
        saved = look.read(site(**{"picture-captioned": '<figure%%MLAI:PART%%><img src="%%MLAI:SRC%%" alt="%%MLAI:ALT%%"><figcaption%%MLAI:AT%%>%%MLAI:WORDS%%</figcaption></figure>',
                                  "picture": '<figure%%MLAI:PART%%><img src="%%MLAI:SRC%%" alt="%%MLAI:ALT%%"><small>%%MLAI:ALT%%</small></figure>'}))
        document = article()
        shown = document["pictures"][next(each for each in document["parts"] if each["kind"] == "picture")["picture"]]
        self.assertTrue(shown["caption"])
        self.holds(f'<figcaption data-at="caption">{shown["caption"]}</figcaption></figure>', page.body_html(document, saved))
        shown["caption"] = ""
        self.holds(f'<small>{shown["alt"]}</small></figure>', page.body_html(document, saved))

    def test_a_page_that_is_open_can_be_drawn_in_another_design(self):
        before, after = look.read(site()), look.read(site(p='<p class="lead-4"%%MLAI:PART%%%%MLAI:AT%%>%%MLAI:WORDS%%</p>'))
        start = json.loads(page.page(article(), look=before, state=STATE, nonce="n0").split('id="mlai-start" nonce="n0">')[1].split("</script>")[0])
        self.assertEqual([start["look"], page.answer(article(), state=STATE, look=before)["look"]], [before.name] * 2)
        self.assertTrue(before.name and after.name and before.name != after.name)
        self.assertEqual((page.answer(article(), state=STATE, look=look.PLAIN)["look"], look.read(b"not gzip").name), ("", ""), "the plain page is nobody's design")
        again = page.redrawn(article(), after)
        self.assertEqual((again["look"], again["fresh"] == start["fresh"]), (after.name, False))
        whole = page.page(article(), look=after, state=STATE, nonce="n0")
        self.assertEqual(re.sub(r'<(style|script)[^>]* nonce="n0">.*?</\1>', "", whole, flags=re.S), again["page"], "all but what is ours")
        self.holds('<p class="lead-4" data-part="intro"', again["page"])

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
