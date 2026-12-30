"""What an author's text says and the website doesn't.

La Vie's author bio carried phrases ("leads our editorial team", "over a decade
of research") that her site never stated.
"""
from unittest import TestCase, mock

from .author_bio_check import about_page_text, author_bio_warnings, unsupported_bio_phrases


ABOUT = ("<html><body><nav>Home</nav><h1>About La Vie</h1><p>Gisele Benkemoun is an architect and the founder "
         "of La Vie. She designs calm, light-filled homes in Sydney.</p><script>var x='decade';</script></body></html>")


class AuthorBioCheckTests(TestCase):
    def test_the_la_vie_bio_phrases_the_site_never_stated_are_returned(self):
        bio = ("Gisele Benkemoun is an architect and the founder of La Vie. She leads our editorial team. "
               "She brings over a decade of research into sustainable homes.")
        phrases = unsupported_bio_phrases(bio, "Gisele Benkemoun is an architect and the founder of La Vie. "
                                               "She designs calm, light-filled homes in Sydney.")
        self.assertEqual(phrases, ["She leads our editorial team.",
                                   "She brings over a decade of research into sustainable homes."])

    def test_script_text_on_the_page_never_supports_a_bio(self):
        text = about_page_text("lavie.example", fetch=lambda url, domain: (ABOUT.encode(), {}))
        self.assertNotIn("decade", text)
        self.assertIn("founder of La Vie", text)

    def test_unsupported_bio_phrases_are_a_warning(self):
        authors = [{"id": "gisele", "bio": "She leads our editorial team."}]
        fetch = mock.Mock(return_value=(ABOUT.encode(), {}))
        warning = author_bio_warnings(authors, "lavie.example", fetch=fetch)
        self.assertEqual(warning["status"], "unsupported")
        self.assertEqual(warning["items"], [{"authorId": "gisele", "phrases": ["She leads our editorial team."]}])

    def test_an_unreadable_about_page_is_unchecked_not_an_error(self):
        def missing(url, domain):
            raise OSError("no route")
        warning = author_bio_warnings([{"id": "a", "bio": "Writes about homes."}], "lavie.example", fetch=missing)
        self.assertEqual(warning["status"], "unchecked")
