from django.test import SimpleTestCase

from roo.native_boost_recaps import valid_recap


class NativeBoostRecapValidationTests(SimpleTestCase):
    def test_accepts_explicit_recap_with_https_social_post(self):
        self.assertTrue(valid_recap("Event recap: Photos from MLAI https://example.test/post"))

    def test_refuses_missing_prefix_link_credentials_and_oversized_text(self):
        for text in (
            "Photos https://example.test/post",
            "Event recap: photos",
            "Event recap: http://example.test/post",
            "Event recap: https://user:password@example.test/post",
            "Event recap: https://localhost/post",
            "Event recap: https://example.test/post" + "a" * 4000,
        ):
            with self.subTest(text=text):
                self.assertFalse(valid_recap(text))
