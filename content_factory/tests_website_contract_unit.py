"""The small checks of what is saved with a run and with a startup's settings."""
from uuid import uuid4

from django.test import SimpleTestCase

from .website_contract import WebsiteAuthorityError, connection_contract, safe_template_seed, sanitized_evidence


class WebsiteContractTests(SimpleTestCase):
    def test_a_connection_comes_whole_or_not_at_all(self):
        self.assertEqual(connection_contract({}), {})
        for generation in (True, 0, 1.1, None, "x"):
            with self.subTest(generation=generation), self.assertRaises(WebsiteAuthorityError):
                connection_contract({"website_connection_id": str(uuid4()), "connection_generation": generation})
        for part in ({"connection_generation": 1}, {"repository_id": 42}, {"connection_target_id": "articles"},
                     {"website_connection_id": "not-an-id", "connection_generation": 1}):
            with self.subTest(part=part), self.assertRaises(WebsiteAuthorityError):
                connection_contract(part)

    def test_a_template_that_still_holds_our_instructions_is_kept_back(self):
        for title in ("EXISTING ARTIFACT", "BASE TEMPLATE", "CODEBASE CONTEXT", "ARTIFACT TO ADAPT",
                      "REPOSITORY CONTEXT", "GENERATION INSTRUCTIONS", "UPDATE INSTRUCTIONS"):
            for heading in ("#", "###", "######"):
                with self.subTest(title=title, heading=heading):
                    body, verdict = safe_template_seed(f"{heading} {title}\nprivate old seed")
                    self.assertIsNone(body)
                    self.assertEqual(verdict["code"], "legacy_template_envelope")
        self.assertEqual(safe_template_seed("<article>Saved template</article>")[0], "<article>Saved template</article>")
        self.assertTrue(safe_template_seed("# Article template\nNative document structure")[1]["valid"])
        self.assertEqual(safe_template_seed("  ")[1]["code"], "template_empty")

    def test_keys_never_stay_in_what_we_save_as_evidence(self):
        value = sanitized_evidence({"github_token": "synthetic", "nested": [{"Authorization": "secret", "path": "a"}]})
        self.assertEqual(value, {"nested": [{"path": "a"}]})
