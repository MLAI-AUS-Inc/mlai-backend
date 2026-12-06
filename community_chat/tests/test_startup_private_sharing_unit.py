"""Database-free checks for Private Pulse sharing emails and helpers."""
from django.test import SimpleTestCase

from founder_tools import update_viewers
from system_email.registry import get_spec
from system_email.render import render

CONTEXT = {
    "startup_name": "La Vie", "startup_logo": "", "inviter_name": "Gisele Santos", "update_title": "November 2026 update",
    "note": "Would love your eyes on <pricing>.", "open_url": "https://api.example/shared/tok/",
    "stop_url": "https://api.example/shared/stop/tok/", "renewal": False, "member": False,
    "chat_url": "https://chat.example", "recipient_masked": "a•••@x.example",
    "asset_base": "https://api.example/static", "reply_to": "",
}


class ShareEmailTests(SimpleTestCase):
    def test_update_email_has_one_button_the_note_escaped_and_a_stop_link(self):
        email = render(get_spec("pulse_private_share"), CONTEXT)
        self.assertEqual(email.subject, "Gisele Santos shared La Vie’s November 2026 update with you")
        self.assertIn("Read the update", email.html)
        self.assertIn("No account or password needed", email.html)
        self.assertIn("&lt;pricing&gt;", email.html)
        self.assertIn(CONTEXT["stop_url"], email.html)
        self.assertIn(CONTEXT["open_url"], email.text)

    def test_invite_and_renewal_subjects(self):
        invite = render(get_spec("pulse_private_share"), {**CONTEXT, "update_title": ""})
        self.assertEqual(invite.subject, "Gisele Santos shared La Vie’s private updates with you")
        renewal = render(get_spec("pulse_private_share"), {**CONTEXT, "update_title": "", "renewal": True})
        self.assertEqual(renewal.subject, "Your new link to La Vie’s updates")
        self.assertNotIn("pricing", renewal.html)


class HelperTests(SimpleTestCase):
    def test_masking_and_names(self):
        self.assertEqual(update_viewers.mask_email(" Alex@NorthCap.vc "), "a•••@northcap.vc")
        self.assertEqual(update_viewers.mask_email("bad"), "")

        class Person:
            first_name, last_name = "Priya", "Nair"
        self.assertEqual(update_viewers.display_name(Person()), "Priya N.")

    def test_bad_tokens_are_invalid_without_a_database(self):
        self.assertEqual(update_viewers.read_link_token("nonsense")[2], "invalid")
        self.assertIsNone(update_viewers.read_cookie("nonsense"))
