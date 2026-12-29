"""What a worker asks for besides work: a key to the founder's repository, and a place for pictures."""
import base64
from datetime import timedelta
import gzip
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import files, queue
from .support import KEY, Worker, founder, website

ALLOWED = {"contents": "write", "pull_requests": "write", "metadata": "read", "checks": "read", "statuses": "write"}


def answer(status, headers=None, **body):
    return Mock(status_code=status, headers=headers or {}, json=lambda: body)


class GitHub:
    """What GitHub says about an installation, and the keys it gives."""

    def __init__(self, installation=None, key=None):
        self.asked = []
        self.answers = {"GET": installation or answer(200, permissions=ALLOWED, suspended_at=None),
                        "POST": key or answer(201, token="ghs_x", expires_at=(timezone.now() + timedelta(minutes=59)).isoformat())}

    def request(self, method, address, *, headers, timeout, allow_redirects, json=None):
        assert allow_redirects is False
        self.asked.append((method, address, json))
        found = self.answers[method]
        if isinstance(found, Exception):
            raise found
        if method == "GET" and found.status_code == 200:
            return answer(200, **{"id": 123, **found.json()})
        if method == "POST" and found.status_code == 201:
            return answer(201, **{"permissions": json["permissions"], **found.json()})
        return found


@override_settings(ROO_API_KEY=KEY)
class Keys(TestCase):
    def setUp(self):
        cache.clear()
        self.worker = Worker()

    def ask(self, github, *, write=True, **site):
        user = founder()
        queue.ask(website(user, **site), "publish", about=("article-1:v1",), user=user)
        job = self.worker.claim()
        with patch("website_adapter.access.github_app_jwt_headers", return_value={"Authorization": "Bearer app"}), \
                patch("website_adapter.access.http_client", github):
            return [self.worker.post(f"{job['id']}/token/", write=write) for _ in range(2)][0]

    def test_a_key_opens_one_repository_and_no_more_than_the_work_needs(self):
        github = GitHub()
        said = self.ask(github).json()
        self.assertEqual(said["token"], "ghs_x")
        self.assertAlmostEqual(said["seconds"], 59 * 60, delta=10)
        method, address, asked = github.asked[1]
        self.assertEqual((method, address), ("POST", "https://api.github.com/app/installations/123/access_tokens"))
        self.assertEqual(asked, {"repository_ids": [42], "permissions": {"contents": "write", "pull_requests": "write", "checks": "read", "statuses": "read"}})
        self.assertEqual([method for method, *_ in github.asked], ["GET", "POST", "POST"], "what they allowed is remembered for a few minutes, a key never is")

    def test_reading_asks_for_reading(self):
        github = GitHub()
        self.ask(github, write=False, repository_id=None)
        self.assertEqual(github.asked[1][2], {"repositories": ["site"], "permissions": {"contents": "read", "pull_requests": "read", "checks": "read",
                                                                                       "statuses": "read"}})

    def test_a_founder_who_took_our_access_away_is_asked_to_connect_again(self):
        for github, site in ((GitHub(installation=answer(404, message="Not Found")), {}), (GitHub(key=answer(422, message="Not in there")), {}),
                             (GitHub(installation=answer(200, permissions=ALLOWED, suspended_at="2026-12-01T00:00:00Z")), {}),
                             (GitHub(installation=answer(200, permissions={**ALLOWED, "contents": "read"})), {}),
                             (GitHub(), {"state": "revoked"}), (GitHub(), {"state": "disconnected"}), (GitHub(), {"installation_id": ""})):
            cache.clear()
            said = self.ask(github, **site)
            self.assertEqual((said.status_code, said.json()["problem"]), (200, "reconnect_github"), said.json())
            self.assertTrue(said.json()["words"])

    def test_trouble_at_github_or_with_our_own_key_is_not_the_founders_problem(self):
        for trouble in (answer(500), answer(401), answer(429), answer(403, {"X-RateLimit-Remaining": "0"}), OSError("no route")):
            cache.clear()
            for github in (GitHub(installation=trouble), GitHub(key=trouble)):
                self.assertEqual(self.ask(github).status_code, 503)

    def test_a_picture_and_a_page_are_kept_in_private(self):
        queue.ask(website(founder()), "check", about=("article-1:v1",))
        job, bucket = self.worker.claim(), Mock()
        with patch("core.firebase_utils.get_storage_bucket", return_value=bucket):
            said = self.worker.post(f"{job['id']}/files/", name="after-1", jpeg=base64.b64encode(b"\xff\xd8picture").decode())
            for wrong in ({"name": "../after"}, {"jpeg": base64.b64encode(b"<html>").decode()}, {"jpeg": "?"}):
                self.assertEqual(self.worker.post(f"{job['id']}/files/", **{"name": "a", "jpeg": base64.b64encode(b"\xff\xd8").decode(), **wrong}).status_code, 400)
        address = f"website-adapter/{job['website']['id']}/{job['id']}/after-1.jpg"
        self.assertEqual(said.json(), {"name": "after-1", "address": address})
        bucket.blob.assert_called_once_with(address)
        bucket.blob().upload_from_string.assert_called_once_with(b"\xff\xd8picture", content_type="image/jpeg")

        page = gzip.compress(b"<!doctype html><p>Ada\xe2\x80\x99s blog</p>")
        with patch("core.firebase_utils.get_storage_bucket", return_value=bucket):
            said = self.worker.post(f"{job['id']}/files/", name="article-phone", page=base64.b64encode(page).decode())
            for wrong in (b"<p>not packed</p>", gzip.compress(b"\xff\xd8"), gzip.compress(b"{}"), page[:-9], gzip.compress(b"<" + bytes(files.MOST_OPEN))):
                self.assertEqual(self.worker.post(f"{job['id']}/files/", name="a", page=base64.b64encode(wrong).decode()).status_code, 400)
        kept = address.replace("after-1.jpg", "article-phone.html.gz")
        self.assertEqual(said.json(), {"name": "article-phone", "address": kept})
        bucket.blob().upload_from_string.assert_called_with(page, content_type="application/gzip")
        with patch("core.firebase_utils.download_storage_object_bytes", return_value=page):
            self.assertEqual(files.page_at(kept), "<!doctype html><p>Ada’s blog</p>")
            for wrong in ("founders/passports/1.html.gz", address):
                with self.assertRaises(ValueError):
                    files.page_at(wrong)
        with patch("core.firebase_utils.create_signed_read_url", return_value="https://signed.test/x") as sign:
            self.assertEqual(files.to_open(address), "https://signed.test/x")
            with self.assertRaises(ValueError):
                files.to_open("founders/passports/1.jpg")
        sign.assert_called_once()
