"""Offline checks of signed direct uploads and verified admin boundaries."""

import json
from unittest.mock import patch
from uuid import UUID, uuid4

import requests
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.tests.test_socials_unit import ACCOUNTS, EDITOR, ROOT, SAM, VIEWER, MockProvider
from community_chat.tests_socials_zernio import response
from community_chat.throttles import CommunityChatScopedThrottle
from core.models import User

URL = "https://media.zernio.com/temp/new_social.mp4"
PUT = ("https://late-media.613d73a46130ed0083c059a837d6511b.r2.cloudflarestorage.com"
       "/temp/new_social.mp4?test=signature")


@override_settings(SOCIALS_ENABLED=True, SOCIALS_ACCOUNTS=json.dumps(ACCOUNTS),
                   SOCIALS_ZERNIO_KEYS='{"team":"fake-team","personal":"fake-personal"}')
class UploadTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("community_chat.socials_personal._check_reserved"))  # No persisted owners here.
        self.provider = MockProvider()
        self.receipt = {"id": "upload-id", "url": URL, "status": "completed"}
        self.presign = {"id": "upload-id", "url": URL, "uploadUrl": PUT, "expiresIn": 3600}
        self.calls = []
        self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", side_effect=self.send))
        self.enterContext(patch.object(CommunityChatScopedThrottle, "allow_request", return_value=True))
        self.enterContext(patch("community_chat.admin_access.is_mlai_admin_user", return_value=True))
        self.device = self.enterContext(patch("community_chat.admin_access.has_verified_installation", return_value=True))
        self.start = {"account_id": "li", "size_bytes": 108_320_685, "request_id": str(uuid4())}

    def send(self, request, **kwargs):
        if request.method == "GET":
            return self.provider.send(request, **kwargs)
        self.calls.append(request)
        self.assertEqual(request.method, "POST")
        if request.url == "https://api.zernio.com/v2/media/uploads":
            return response(self.presign, 201)
        self.assertEqual(request.url, "https://api.zernio.com/v2/media/uploads/upload-id/complete")
        return response(self.receipt)

    def upload(self, body, *, user=SAM, status=200, complete=False):
        path = ROOT + ("uploads/complete/" if complete else "uploads/")
        req = APIRequestFactory().post(path, body, format="json")
        force_authenticate(req, user=User(pk=UUID(user).int, is_active=True, community_chat_profile_id=UUID(user)))
        result = resolve(path).func(req)
        self.assertEqual(result.status_code, status)
        self.assertEqual(result["Cache-Control"], "no-store")
        return result.data

    def done(self):
        return {"account_id": "li", "upload_token": self.upload(self.start)["upload_token"]}

    def test_reusable_idempotency_key_but_no_provider_secret(self):
        first = self.upload(self.start)
        self.assertEqual(first["upload_url"], PUT)
        self.assertEqual(set(first), {"upload_url", "upload_token"})
        self.assertNotIn("fake-team", str(first))
        body = self.done()
        self.assertEqual(self.calls[0].headers["Idempotency-Key"], self.calls[1].headers["Idempotency-Key"])
        self.assertEqual(json.loads(self.calls[0].body),
                         {"filename": "social.mp4", "contentType": "video/mp4", "size": 108_320_685})
        self.assertEqual(self.upload(body, complete=True), {"video_url": URL})

    def test_not_a_publisher_or_not_verified(self):
        with patch("community_chat.admin_access.is_mlai_admin_user", return_value=False):
            self.upload(self.start, user=VIEWER, status=403)
        self.upload(dict(self.start, account_id="private"), user=EDITOR, status=403)
        self.device.return_value = False
        self.upload(self.start, status=403)
        self.assertFalse(self.calls)

    def test_reject_changed_actor_account_expired_or_corrupt_ticket(self):
        body = self.done()
        self.upload(body, complete=True, user=EDITOR, status=403)
        self.upload(dict(body, account_id="ig"), complete=True, status=403)
        self.upload(dict(body, upload_token=body["upload_token"] + "x"), complete=True, status=400)
        with patch("django.core.signing.time.time", return_value=4_000_000_000):
            self.upload(body, complete=True, status=400)
        self.assertEqual(len(self.calls), 1)

    def test_only_signed_paths_with_exact_media_and_storage_origins(self):
        for change in ({"uploadUrl": PUT.replace("late-media", "evil")},
                       {"uploadUrl": PUT.replace("new_social", "other")},
                       {"id": "../elsewhere"}, {"url": URL.replace("media.", "evil.")}):
            with patch.dict(self.presign, change):
                self.upload(self.start, status=503)

    def test_no_completion_on_mismatched_or_incomplete_receipt(self):
        body = self.done()
        for change in ({"id": "another-id"}, {"url": URL + "x"}, {"status": "pending"}):
            with patch.dict(self.receipt, change):
                self.upload(body, complete=True, status=503)
        self.provider.bad_identity = "li"
        self.upload(body, complete=True, status=503)

    def test_limit_inputs_before_contacting_provider(self):
        for size in ("1", 1.2, True, 0, -1, 500 * 1024 * 1024 + 1):
            self.upload(dict(self.start, size_bytes=size), status=400)
        self.upload(dict(self.start, request_id="unknown"), status=400)
        self.assertFalse(self.calls)

    def test_admin_image_route_requires_real_png_owner_and_completed_receipt(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .test_socials_media_bytes import picture

        path = ROOT + "uploads/image/"
        png = picture()
        account = User(pk=UUID(SAM).int, is_active=True, community_chat_profile_id=UUID(SAM))
        cdn = URL.replace(".mp4", ".png")
        put = PUT.replace(".mp4", ".png")
        puts = []

        def run(data=png, actor=account):
            req = APIRequestFactory().post(path, {
                "account_id": "private", "request_id": str(uuid4()),
                "file": SimpleUploadedFile("secret.png", data, "image/png"),
            }, format="multipart")
            force_authenticate(req, user=actor)
            reply = resolve(path).func(req)
            self.assertEqual(reply["Cache-Control"], "no-store")
            self.assertNotIn("signature", str(reply.data))
            return reply

        def send(request, **kwargs):
            if request.method == "PUT":
                self.assertEqual(request.url, put)
                self.assertEqual(request.headers["Content-Type"], "image/png")
                puts.append(request.body.read())
                return response(b"", 204)
            return self.send(request, **kwargs)

        with patch.object(requests.adapters.HTTPAdapter, "send", side_effect=send):
            self.assertEqual(run(actor=User(pk=2, is_active=True, community_chat_profile_id=UUID(EDITOR))).status_code, 403)
            self.assertEqual(run(picture("JPEG")).status_code, 400)
            self.assertFalse(self.calls)
            self.presign.update(url=cdn, uploadUrl=put.replace("late-media", "wrong"))
            self.assertEqual(run().status_code, 503)
            self.assertFalse(puts)
            self.presign.update(uploadUrl=put)
            self.assertEqual(run().status_code, 503)
            self.receipt.update(url=cdn)
            result = run()
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["image_url"], cdn)
            self.assertEqual(puts, [png, png])
            self.assertNotIn("secret.png", str(self.calls[0].body))
