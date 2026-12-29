"""Pure receipt checks with no Django, storage, GitHub or browser dependencies."""
from types import SimpleNamespace
from unittest import TestCase

from ..withdrawal_receipt import completed, snapshot


class Outcomes(TestCase):
    article = {"title": "Winter", "link": "https://garden.example/notes/winter"}
    listing = {"title": "Your articles page", "link": "https://garden.example/notes"}
    alternate = {"title": "Your articles page", "link": "https://garden.example/journal"}
    page = SimpleNamespace(made={"addresses": ["/notes", "/journal"]})

    def test_custom_listing_is_retained_and_article_is_verified(self):
        choice = {"list": [self.article, self.listing, self.alternate], "retained": []}
        review = snapshot(choice, self.page)
        result = {"articles_page": "theirs", "opened": True, "verified_removed": [self.article["link"]]}
        receipt = completed({"buttons": []}, review, result, disconnect=False, keep=False)
        self.assertEqual(receipt["list"], [self.article])
        self.assertEqual(receipt["retained"], [self.listing, self.alternate])
        self.assertEqual(receipt["title"], "Removal verified")
        self.assertIn("stayed", receipt["words"])
        self.assertIn("still connected", receipt["words"])
        self.assertEqual(choice["list"], [self.article, self.listing, self.alternate])

    def test_listing_only_stayed_after_disconnect(self):
        review = snapshot({"list": [self.listing, self.alternate], "retained": []}, self.page)
        result = {"articles_page": "theirs", "daily_stopped": True, "research_paused": True, "cleanup_unconfirmed": True}
        receipt = completed({}, review, result, disconnect=True, keep=False)
        self.assertFalse(receipt["list"])
        self.assertEqual(receipt["retained"], review["list"])
        self.assertIn("Articles page kept", receipt["title"])
        for phrase in ("discovery stopped", "research schedules were paused", "unfinished MLAI requests"):
            self.assertIn(phrase, receipt["words"])

    def test_unchecked_routes_are_never_called_verified(self):
        review = snapshot({"list": [self.article, self.listing, self.alternate], "retained": []}, self.page)
        result = {"articles_page": "gone", "opened": True, "verified_removed": [self.article["link"]]}
        receipt = completed({}, review, result, disconnect=True, keep=False)
        self.assertEqual(receipt["list"], review["list"])
        self.assertIn("Check the public pages", receipt["title"])
        self.assertEqual(receipt["retained"], [])
        delayed = completed({}, review, {**result, "still_shown": "not_seen_live"}, disconnect=True, keep=False)
        self.assertIn("updating", delayed["title"])
        for result in (receipt, delayed):
            self.assertIn("website manager", result["words"])
            self.assertIn("private drafts stay", result["words"])
            self.assertIn("GitHub app permissions", result["words"])
            self.assertNotIn("Removal verified", result["title"])

    def test_existing_listing_is_never_mistaken_for_the_last_article(self):
        review = snapshot({"list": [self.article], "retained": [self.listing]}, None)
        receipt = completed({}, review, {"articles_page": "theirs"}, disconnect=True, keep=False)
        self.assertEqual(receipt["list"], [self.article])
        self.assertEqual(receipt["retained"], [self.listing])

    def test_disconnect_and_keep_needs_no_claim_of_public_verification(self):
        review = snapshot({"list": [], "retained": [self.listing, self.article]}, None)
        receipt = completed({}, review, {"kept": 1}, disconnect=True, keep=True)
        self.assertIn("Pages kept in your code", receipt["title"])
        self.assertEqual(receipt["retained"], review["retained"])
        self.assertEqual(receipt["list"], [])
