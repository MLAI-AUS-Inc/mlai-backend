"""Offline Zernio v2 transport tests, inspecting the actual prepared HTTP requests."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from .socials_zernio import ZernioClient, ZernioError


def response(payload, status=200, headers=None):
    reply = requests.Response()
    reply.url = "https://api.zernio.com/v2/posts"
    reply.request = requests.Request("POST", reply.url).prepare()
    reply.status_code = status
    reply.headers.update(headers or {})
    reply._content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    reply._content_consumed = True
    return reply


def page(rows, cursor=None):
    return response({"data": rows, "pagination": {"hasMore": cursor is not None, "nextCursor": cursor}})


class ZernioTransportTests(unittest.TestCase):
    def setUp(self):
        self.send = self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send"))
        self.client = ZernioClient("synthetic-unit-test-key")
        self.when = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds")
        self.create = {
            "account_id": "account-1", "platform": "linkedin", "content": "Example caption",
            "scheduled_for": self.when, "external_id": "pilot:123", "idempotency_key": "op-1",
        }

    def request(self, index=-1):
        call = self.send.call_args_list[index]
        request = call.args[0]
        self.assertEqual(request.headers["Authorization"], "Bearer synthetic-unit-test-key")
        self.assertTrue(request.url.startswith("https://api.zernio.com/v2/"))
        self.assertFalse(call.kwargs["proxies"])
        self.assertTrue(call.kwargs["verify"])
        self.assertEqual(call.kwargs["timeout"], (2, 6))
        return request

    def test_connection_and_post_reads_include_target_details(self):
        account = {"id": "account-1", "status": "connected", "metadata": {"type": "organization"}}
        post = {"id": "job-1", "platforms": [{"platform": "linkedin", "accountId": "account-1"}]}
        self.send.side_effect = [response(account), response(post)]
        self.assertEqual(self.client.get_account("account-1"), account)
        self.assertEqual(self.client.get_post("job-1"), post)
        self.assertEqual(self.request(0).path_url, "/v2/accounts/account-1?include=metadata")
        self.assertEqual(self.request().path_url, "/v2/posts/job-1?include=platformOptions%2Cmetadata")

    def test_default_destination_is_unique_across_pages(self):
        target = {"kind": "organization", "isDefault": True, "urn": "urn:li:organization:12"}
        self.send.side_effect = [page([], "next"), page([target])]
        self.assertEqual(self.client.default_destination("a1"), target)
        self.assertEqual(self.request().path_url, "/v2/accounts/a1/destinations?limit=100&cursor=next")
        for results in ([], [target, {"kind": "member", "isDefault": True}]):
            self.send.side_effect = [page(results)]
            with self.assertRaisesRegex(ZernioError, "unavailable"):
                self.client.default_destination("a1")

    def test_discovery_follows_empty_pages_and_retains_all_filters(self):
        first, last = {"id": "1"}, {"id": "2"}
        self.send.side_effect = [page([first], "a + b"), page([], "b"), page([last])]
        start, end = "2031-05-01T00:00:00Z", "2031-06-01T00:00:00Z"
        self.assertEqual(self.client.list_posts("account-1", start, end), [first, last])
        for i, cursor in enumerate([None, "a + b", "b"]):
            request = self.request(i)
            self.assertEqual(request.method, "GET")
            url = urlsplit(request.url)
            self.assertEqual(url.path, "/v2/posts")
            expected = {
                "accountId": ["account-1"], "fromDate": [start], "toDate": [end],
                "limit": ["100"], "include": ["platformOptions,metadata"],
            }
            if cursor:
                expected["cursor"] = [cursor]
            self.assertEqual(parse_qs(url.query), expected)

    def test_uncertain_create_lookup_uses_account_and_exact_external_id(self):
        self.send.side_effect = [page([], "next"), page([{"id": "post"}])]
        self.assertEqual(self.client.find_posts("a1", "mlai:123"), [{"id": "post"}])
        for i in (0, 1):
            query = parse_qs(urlsplit(self.request(i).url).query)
            self.assertEqual(query["accountId"], ["a1"])
            self.assertEqual(query["externalId"], ["mlai:123"])
            self.assertNotIn("fromDate", query)

    def test_partial_results_are_not_returned_as_complete(self):
        for broken in [
            response({"data": []}), response({"data": [], "pagination": {"hasMore": True}}),
            response({"data": [], "pagination": {"hasMore": 0}}),
            response({"data": [], "pagination": {"hasMore": False, "nextCursor": "next"}}),
            page(["bad"]), page([], "first"), response({}, 503),
        ]:
            with self.subTest(reply=broken):
                self.send.side_effect = [page([{"id": "job-1"}], "first"), broken]
                with self.assertRaises(ZernioError):
                    self.client.list_posts("a1", self.when, self.when)

    def test_pagination_has_a_hard_limit(self):
        self.send.side_effect = (page([], str(i)) for i in range(11))
        with self.assertRaisesRegex(ZernioError, "incomplete"):
            self.client.find_posts("a1", "pilot:123")
        self.assertEqual(self.send.call_count, 10)

    def test_create_linkedin_and_optionally_pin_the_organisation(self):
        self.send.side_effect = [response({"id": "q1"}, 201), response({"id": "q2"}, 201)]
        self.assertEqual(self.client.create_post(**self.create), {"id": "q1"})
        request = self.request()
        self.assertEqual((request.method, request.path_url), ("POST", "/v2/posts"))
        self.assertEqual(request.headers["Idempotency-Key"], "op-1")
        self.assertEqual(json.loads(request.body), {
            "content": "Example caption", "externalId": "pilot:123",
            "scheduledFor": self.when, "timezone": "Australia/Melbourne",
            "platforms": [{"platform": "linkedin", "accountId": "account-1"}],
        })
        self.client.create_post(
            **{**self.create, "idempotency_key": "op-2", "external_id": "pilot:124"},
            organization_urn="urn:li:organization:123", image_url="https://example.org/1.jpg",
        )
        body = json.loads(self.request().body)
        self.assertEqual(body["mediaItems"], [{"type": "image", "url": "https://example.org/1.jpg"}])
        self.assertEqual(body["platforms"][0]["platformOptions"], {"organizationUrn": "urn:li:organization:123"})

    def test_instagram_requires_media_and_uses_default_feed_for_an_image(self):
        self.create["platform"] = "instagram"
        with self.assertRaisesRegex(ZernioError, "invalid"):
            self.client.create_post(**self.create)
        self.send.assert_not_called()
        self.send.return_value = response({"id": "q2"}, 201)
        self.client.create_post(**self.create, image_url="https://example.org/1.jpg")
        body = json.loads(self.request().body)
        self.assertEqual(body["platforms"], [{"platform": "instagram", "accountId": "account-1"}])
        self.assertEqual(body["mediaItems"], [{"type": "image", "url": "https://example.org/1.jpg"}])

    def test_instagram_reel_keeps_invitations_distinct_from_caption_mentions(self):
        self.send.return_value = response({"id": "q2"}, 201)
        media = "https://example.org/1.mp4"
        self.client.create_post(**dict(self.create, platform="instagram", content="@sam"),
                                video_url=media, collaborators=["sam"])
        body = json.loads(self.request().body)
        self.assertEqual(body["content"], "@sam")
        self.assertEqual(body["platforms"], [{"platform": "instagram", "accountId": "account-1",
                                              "platformOptions": {"collaborators": ["sam"]}}])
        self.assertEqual(body["mediaItems"], [{"type": "video", "url": media}])

    def test_invalid_video_and_share_combinations_never_submit(self):
        video = "https://example.org/1.mp4"
        for fields in (
            {"video_url": video, "image_url": "https://example.org/1.jpg"},
            {"video_url": video, "collaborators": ["sam"]},
            {"video_url": video, "platform": "tiktok", "audience": "SELF_ONLY", "own_brand": False},
            {"video_url": video, "duration_seconds": 10},
            {"reshare_url": "urn:li:share:123"},
            {"reshare_url": "urn:li:share:123", "organization_urn": "urn:li:organization:12", "video_url": video},
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ZernioError, "invalid"):
                self.client.create_post(**{**self.create, **fields})
        self.send.assert_not_called()

    def test_tiktok_video_does_not_reuse_photo_limits(self):
        limits = {
            "platform": "tiktok", "canPostMore": True, "creator": {"nickname": "Creative Team"},
            "privacyLevels": [{"value": "PUBLIC_TO_EVERYONE"}, {"value": "UNKNOWN"}],
            "postingLimits": {"maxVideoDurationSec": 3600, "interactionSettings": {}},
        }
        self.send.side_effect = [response(limits), response(dict(limits, canPostMore=False))]
        self.assertEqual(self.client.video_limits("account-1"), (["PUBLIC_TO_EVERYONE"], 3600))
        self.assertEqual(self.request().path_url, "/v2/accounts/account-1/publishing-limits?mediaType=video")
        self.assertEqual(self.client.video_limits("account-1"), ([], 3600))
        for maximum in (True, 0, -1, None, "60", float("nan"), float("inf")):
            self.send.side_effect = [response(dict(limits, postingLimits={"maxVideoDurationSec": maximum}))]
            with self.assertRaisesRegex(ZernioError, "unavailable"):
                self.client.video_limits("account-1")

    def test_move_only_changes_the_time_and_cancel_requires_a_receipt(self):
        self.send.side_effect = [
            response({"id": "q1", "scheduledFor": self.when}), response({"id": "q1", "deleted": True}),
            response({"id": "q2", "deleted": True}), response({"id": "q1", "deleted": 1}),
        ]
        self.assertEqual(self.client.reschedule_post("q1", self.when)["scheduledFor"], self.when)
        request = self.request()
        self.assertEqual((request.method, request.path_url), ("PATCH", "/v2/posts/q1"))
        self.assertEqual(json.loads(request.body), {"scheduledFor": self.when})
        self.client.cancel_post("q1")
        self.assertEqual((self.request().method, self.request().path_url), ("DELETE", "/v2/posts/q1"))
        for _ in range(2):
            with self.assertRaisesRegex(ZernioError, "incomplete"):
                self.client.cancel_post("q1")

    def test_prevent_immediate_publishing_and_invalid_targets(self):
        for invalid in ["yesterday", "2000-01-01T00:00:00Z", "2099-01-01T00:00:00"]:
            with self.assertRaisesRegex(ZernioError, "invalid"):
                self.client.reschedule_post("q1", invalid)
            with self.assertRaisesRegex(ZernioError, "invalid"):
                self.client.create_post(**{**self.create, "scheduled_for": invalid})
        for override in [{"platform": "x"}, {"platform": "tiktok"}, {"platform": "facebook"}, {"idempotency_key": ""}, {"account_id": ".."}]:
            with self.assertRaisesRegex(ZernioError, "invalid"):
                self.client.create_post(**{**self.create, **override})
        for value in ["../accounts/a", "a?other", "ab%2F", "a/b", ""]:
            with self.assertRaisesRegex(ZernioError, "invalid"):
                self.client.cancel_post(value)
        self.send.assert_not_called()

    def test_no_redirects_or_automatic_retries_and_no_provider_detail_in_errors(self):
        for reply, code in [
            (response({}, 307, {"Location": "https://example.invalid/redirect"}), "unavailable"),
            (requests.Timeout("private details"), "timeout"),
            (requests.ConnectionError("private details"), "unavailable"),
            (response({"error": "private details"}, 403), "unauthorized"),
            (response({}, 404), "not_found"), (response({}, 409), "conflict"),
            (response({}, 422), "invalid"), (response({}, 429), "rate_limited"),
            (response({}, 502), "unavailable"), (response({"post": {"id": "old"}}), "incomplete"),
            (response(b"not JSON"), "incomplete"), (response(b" " * (2 * 1024 * 1024 + 1)), "incomplete"),
        ]:
            with self.subTest(code=code):
                self.send.reset_mock()
                self.send.side_effect = [reply]
                with self.assertRaises(ZernioError) as error:
                    self.client.create_post(**self.create)
                self.assertEqual(str(error.exception), code)
                self.assertEqual(error.exception.code, code)
                self.assertEqual(self.send.call_count, 1)
