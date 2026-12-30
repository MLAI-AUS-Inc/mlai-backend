"""Private callback metadata must never become a public installation picture."""

import base64
from types import SimpleNamespace as Obj
from unittest.mock import patch

from django.test import SimpleTestCase

from agent_runtime import connected_profile as profiles, private_inbox_link, grok_routine_link
from startup_updates.mcp.chat_reply import _recipient_revision


def make_binding(app, digest="first"):
    link = grok_routine_link if app == "grok-bot" else private_inbox_link
    cursor = {link.KEY: {"channel": "one", "nonce": "current", "context": "room", "digest": digest}}
    row = Obj(pk=5, owner_id=11, app_id=app, native_cursor=cursor)
    args = [row, None, "one", link.draft_revision(row)]
    if app == "grok-bot":
        return link.Binding(*args, "bot", "", "", "")
    return link.Binding(*args)


class PrivatePictureTests(SimpleTestCase):
    def test_only_bounded_raster_agent_pictures_are_cached(self):
        for app in ("grok-bot", "meta-muse", "claude-duet"):
            with self.subTest(app=app), patch.object(profiles.bridge_signin, "cache") as cache:
                binding = make_binding(app)
                for invalid in ("https://example.test/me", "<svg>", "a" * 40000,
                                base64.b64encode(b"not a picture").decode()):
                    profiles.receive_picture(binding, {"mlai/agentPicture": invalid})
                cache.set.assert_not_called()
                from io import BytesIO
                from PIL import Image
                stream = BytesIO()
                Image.new("RGB", (3, 3)).save(stream, format="PNG")
                data = stream.getvalue()
                profiles.receive_picture(binding, {"mlai/agentPicture": base64.b64encode(data).decode()})
                cache.set.assert_called_once_with(profiles._private_key(binding), (data, "image/png"), timeout=86400)
                profiles.receive_picture(binding, {"mlai/agentPicture": None})
                cache.delete.assert_called_once_with(profiles._private_key(binding))
                other = make_binding(app)
                other.installation.owner_id = 12
                self.assertNotEqual(profiles._private_key(binding), profiles._private_key(other))

    def test_paired_inbox_rekey_invalidates_review_and_image_without_losing_history(self):
        for app in ("meta-muse", "claude-duet"):
            old, new = make_binding(app), make_binding(app, "replacement")
            self.assertEqual(old.fingerprint(), new.fingerprint())
            self.assertNotEqual(_recipient_revision(old), _recipient_revision(new))
            self.assertNotEqual(profiles._profile_revision(old), profiles._profile_revision(new))
            self.assertNotEqual(profiles._private_key(old), profiles._private_key(new))

    def test_delivery_controls_are_independent_of_profile_access(self):
        from agent_runtime import native_providers
        with self.settings(PULSE_AGENT_CHAT_REPLY_SAVE_ENABLED=True, PULSE_AGENT_APPS_DISABLED=["grok-bot"]):
            for app, mode, delivery in [("grok-bot", "grok_routine", "routine"),
                                        ("meta-muse", "private_inbox", "inbox"),
                                        ("claude-duet", "private_inbox", "inbox"),
                                        ("openai-dot", None, "direct")]:
                fields = {"native_link_mode": mode, "native_pulse_binding_revision": "v1",
                          "native_inbox_paired": True, "native_profile_available": True}
                result = native_providers.pulse_fields(app, fields)
                self.assertEqual(result["native_pulse_available"], app != "grok-bot")
                self.assertEqual(result["native_pulse_delivery"], delivery)
                self.assertTrue(fields["native_profile_available"])
                if app == "grok-bot":
                    self.assertIn("paused", result["native_pulse_unavailable_reason"])
