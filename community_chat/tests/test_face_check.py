"""Exercise the real endpoints and email renderer with no DB, delivery or camera."""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from community_chat import face_check
from community_chat.email_codes import code_digest, pending_face_digest
from system_email.registry import get_spec
from system_email.render import render

API = "https://api.example.com"


@override_settings(
    COMMUNITY_CHAT_SIGNUP_ENABLED=True, COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED=True,
    DEFAULT_BACKEND_URL=API, SYSTEM_EMAIL_RESEND_MESSAGES=("chat_sign_in_code",),
)
class SignupFaceTests(SimpleTestCase):
    def setUp(self):
        self.pk = uuid4()
        self.ticket = self.link(self.pk)
        self.path = reverse("chat_face_step")
        self.manager = self.enterContext(patch.object(face_check.CommunityChatEmailCodeChallenge, "objects"))
        self.pending = self.manager.filter.return_value.exclude.return_value
        self.pending.exists.return_value = True
        self.pending.update.return_value = 1
        self.clock = self.enterContext(patch("community_chat.face_check.time.time_ns", return_value=0))

    def link(self, pk):
        with patch("system_email.api.send") as send:
            face_check.send_signup_link("test@example.com", SimpleNamespace(pk=pk), "face.test", uuid4())
        self.assertEqual(send.call_args.args[0], "chat_signup_face")
        context = send.call_args.kwargs["context"]
        msg = render(get_spec("chat_signup_face"), context)
        url = context["check_url"]
        self.assertIn(url, msg.text)
        self.assertIn(url, msg.html)
        self.assertNotIn(url, msg.subject)
        self.assertNotIn("verification_code", context)
        self.assertTrue(url.startswith(API + reverse("chat_face_page") + "#"))
        return url.split("#")[1]

    def post(self, **data):
        return self.client.post(self.path, {"ticket": self.ticket, **data}, content_type="application/json",
                                HTTP_ORIGIN=API)

    def turn(self):
        first = self.post().json()
        self.assertEqual(first["phase"], "turn")
        self.clock.return_value = 2_000_000_000
        return {"proof": first["proof"], "events": [["centre", 540], [first["target"], 950], ["centre", 1300]]}

    def blink(self):
        second = self.post(**self.turn()).json()
        self.assertEqual(second["phase"], "blink")
        self.clock.return_value = 4_000_000_000
        return {"proof": second["proof"], "events": [
            ["closed", 300], ["open", 420], ["closed", 750], ["open", 850],
        ][:second["target"] * 2]}

    def test_no_camera_on_get_and_isolated_assets(self):
        page = self.client.get(reverse("chat_face_page"))
        self.assertContains(page, "Start camera")
        self.assertContains(page, "human spaces human")
        self.assertIn("frame-ancestors 'none'", page["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", page["Content-Security-Policy"])
        self.assertIn("camera=(self)", page["Permissions-Policy"])
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page["Referrer-Policy"], "no-referrer")
        self.manager.filter.assert_not_called()

    def test_requires_both_prompts_and_pending_digest_then_issues_once(self):
        last = self.blink()
        self.pending.update.assert_not_called()
        with patch("community_chat.face_check.secrets.randbelow", return_value=142):
            completed = self.post(**last)
        self.assertEqual(completed.json(), {"code": "000142"})
        self.assertIn("no-store", completed["Cache-Control"])
        filters = self.manager.filter.call_args.kwargs
        self.assertEqual(filters["pk"], self.pk)
        self.assertEqual(filters["code_digest"], pending_face_digest(self.pk, "face.test"))
        self.assertEqual(filters["onboarding_version"], 1)
        for name in ("invalidated_at__isnull", "consumed_at__isnull", "user_id__isnull"):
            self.assertTrue(filters[name])
        self.assertIn("expires_at__gt", filters)
        self.assertIn("attempt_count__lt", filters)
        self.pending.update.assert_called_once_with(code_digest=code_digest(self.pk, "000142"))
        self.pending.update.return_value = 0
        self.assertEqual(self.post(**last).status_code, 400)

    def test_rejects_tamper_cross_link_and_out_of_order(self):
        self.assertEqual(self.post(ticket="broken").status_code, 400)
        self.assertEqual(self.post(success=True).status_code, 400)
        self.assertEqual(self.post(ticket={}).status_code, 400)
        self.manager.filter.assert_not_called()
        turn = self.turn()
        self.assertEqual(self.post(**turn, ticket=self.link(uuid4())).status_code, 400)
        self.assertEqual(self.post(**{**turn, "proof": turn["proof"] + "x"}).status_code, 400)
        turn["events"][1][0] = "wrong"
        self.assertEqual(self.post(**turn).status_code, 400)
        self.pending.update.assert_not_called()

    def test_rejects_bad_timing_and_missing_reopen(self):
        last = self.blink()
        self.clock.return_value = 2_010_000_000
        self.assertEqual(self.post(**last).status_code, 400)
        self.clock.return_value = 99_000_000_000
        self.assertEqual(self.post(**last).status_code, 400)
        self.clock.return_value = 4_000_000_000
        last["events"].pop()
        self.assertEqual(self.post(**last).status_code, 400)
        self.pending.update.assert_not_called()

    def test_disabled_invalidated_and_foreign_origin(self):
        self.pending.exists.return_value = False
        self.assertEqual(self.post().status_code, 400)
        with self.settings(COMMUNITY_CHAT_SIGNUP_ENABLED=False):
            self.assertEqual(self.post().status_code, 404)
        response = self.client.post(self.path, {"ticket": self.ticket}, content_type="application/json",
                                    HTTP_ORIGIN="https://example.org")
        self.assertEqual(response.status_code, 400)
        self.pending.update.assert_not_called()

    def test_rate_limit_and_no_fallback_to_mail_with_an_otp(self):
        for _ in range(36):
            self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 429)
        with self.settings(SYSTEM_EMAIL_RESEND_MESSAGES=()), self.assertRaises(RuntimeError):
            face_check.send_signup_link("test@example.com", SimpleNamespace(pk=self.pk), "face.test", uuid4())
