"""Keep a marked article body and its title together in the live content proof."""

from unittest import TestCase

from .article_live_evidence import compare_live_body


URL = "https://site.example.test/articles/example"
TITLE = "A reviewed article"
BODY = ("<p>This fixture has enough substantive text to verify the article as published. "
        "The approved article remains the only text included in the evidence even if the page "
        "surrounds it with menus, dates and other site content.</p>")


class MarkedArticleBodyTests(TestCase):
    def compare(self, article):
        approved = f"<article><h1>{TITLE}</h1>{BODY}</article>"
        deployed = f'<html><head><link rel="canonical" href="{URL}"></head><body>{article}</body></html>'
        return compare_live_body(approved, deployed.encode(), canonical_url=URL)

    def test_reuses_exact_hash_with_title_in_header_of_marked_article(self):
        observed = self.compare(f"<article><header><h1>{TITLE}</h1></header><time>1 January</time>"
                                f"<div data-article-content>{BODY}</div><footer>Other links</footer></article>")
        self.assertEqual(observed["state"], "verified")
        self.assertEqual(observed["observed_body_sha256"], observed["expected_body_sha256"])
        self.assertNotIn("1 January", observed["observed_body_text"])

    def test_preserves_original_shape_inside_body(self):
        observed = self.compare(f"<main data-cf-article-body><h1>{TITLE}</h1>{BODY}</main>")
        self.assertEqual(observed["state"], "verified")

    def test_changed_title_or_body_never_uses_the_approved_hash(self):
        for title, body in (("A different title", BODY), (TITLE, BODY.replace("published", "reported"))):
            with self.subTest(title=title):
                observed = self.compare(f"<article><h1>{title}</h1><div data-article-content>{body}</div></article>")
                self.assertEqual(observed["state"], "content_mismatch")

    def test_ambiguous_unrelated_and_hidden_titles_are_refused(self):
        marked = f"<div data-article-content>{BODY}</div>"
        for html in (
            f"<h1>{TITLE}</h1><article>{marked}</article>",
            f"<article><h1>{TITLE}</h1><h1>Another</h1>{marked}</article>",
            f"<article><h1>{TITLE}</h1>{marked}</article><article>Related</article>",
            f"<article><nav><h1>{TITLE}</h1></nav>{marked}</article>",
            f'<article><header aria-hidden="true"><h1>{TITLE}</h1></header>{marked}</article>',
            f"<article><h1>{TITLE}</h1>{marked}{marked}</article>",
        ):
            with self.subTest(html=html):
                with self.assertRaisesRegex(ValueError, "unique article body and title"):
                    self.compare(html)
