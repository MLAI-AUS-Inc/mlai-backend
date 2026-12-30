"""Review-only calendar operations, including concurrent tool retries without a DB."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from startup_updates.mcp import review_calendar as review

READ, WRITE = "get_social_calendar", "schedule_social_post"
WINDOW = {"start": "2027-01-02", "end": "2027-01-03"}
NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                      "LOCATION": "review-calendar-tests"}})
class ReviewCalendarTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.enterContext(patch.object(review, "now", return_value=NOW))
        self.grant = "opaque-internal-grant"
        self.args = {"accountId": review.ACCOUNT_ID, "requestId": str(uuid4()), "confirmed": True,
                     "content": "Fictional test caption", "scheduledFor": "2027-01-01T13:00:00Z"}

    def test_readback_is_explicitly_simulated_and_grant_private(self):
        result = review.call(self.grant, WRITE, self.args)
        calendar = review.call(self.grant, READ, WINDOW)
        for response in (calendar, result):
            self.assertIs(response["simulation"], True)
            self.assertIs(response["willPublish"], False)
            self.assertNotIn(self.grant, json.dumps(response))
            self.assertNotIn(self.args["requestId"], json.dumps(response))
        self.assertEqual(calendar["accounts"], [result["account"]])
        account = result["account"]
        self.assertEqual(account["id"], "mlai_review_page")
        self.assertEqual(account["label"], "MLAI review Page (test only, never publishes)")
        self.assertFalse(account["can_publish"])
        self.assertTrue(account["can_simulate"])
        self.assertTrue(result["confirmed"])
        post = result["post"]
        self.assertEqual(post["status"], "simulated")
        self.assertEqual(post["melbourne_time"], "2027-01-02T00:00:00+11:00")
        self.assertEqual(post["scheduled_for"], self.args["scheduledFor"])
        self.assertEqual(post["content"], self.args["content"])
        self.assertEqual(calendar["posts"], [post])
        self.assertEqual(review.call("second-grant", READ, WINDOW)["posts"], [])
        other = review.call("second-grant", WRITE, dict(self.args, content="Different text"))
        self.assertNotEqual(other["post"]["id"], post["id"])
        self.assertEqual(review.call(self.grant, READ, WINDOW), calendar)

    def test_melbourne_midnight_end_exclusive_sorted_offset(self):
        for at in ("2027-01-03T00:00:00+11:00", "2027-01-02T23:59:59.000+11:00",
                   "2027-01-01T23:59:59+11:00", self.args["scheduledFor"]):
            review.call(self.grant, WRITE, dict(self.args, scheduledFor=at, requestId=str(uuid4())))
        posts = review.call(self.grant, READ, WINDOW)["posts"]
        self.assertEqual([post["scheduled_for"] for post in posts],
                         ["2027-01-01T13:00:00Z", "2027-01-02T12:59:59Z"])
        page = review.call(self.grant, READ, dict(WINDOW, offset=1))
        self.assertEqual(page["posts"], posts[1:])
        self.assertIsNone(page["nextOffset"])

    def test_rejects_bad_grants_unknown_tools_and_invalid_windows(self):
        for grant in (None, "", "  ", 123):
            with self.assertRaises(PermissionDenied):
                review.call(grant, READ, WINDOW)
        with self.assertRaises(ValidationError):
            review.call(self.grant, "publish", self.args)
        for args in (None, {}, dict(WINDOW, offset=False), dict(WINDOW, offset=-1),
                     dict(WINDOW, accountId="real"), dict(WINDOW, start="20270102"),
                     dict(WINDOW, end="2027-01-02"), dict(WINDOW, end="2027-02-14")):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                review.call(self.grant, READ, args)

    def test_only_confirmed_future_text_for_fictional_account(self):
        for account in ("real", "personal", None, [review.ACCOUNT_ID]):
            with self.assertRaises(PermissionDenied):
                review.call(self.grant, WRITE, dict(self.args, accountId=account))
        for field, values in {
            "content": ["", " ", None, "x" * 3001, "https://example.test", "www.example.test",
                        "A link example.com", "//127.0.0.1/", "file:/tmp/test"],
            "requestId": ["", None, [], "invalid"],
            "scheduledFor": ["2027-01-02T00:00:00", "2027-01-01T12:09:59Z", "2027-01-02T00:00:00.123Z",
                             "2027-06-30T12:00:01Z", "2027-02-30T00:00:00Z", None],
            "confirmed": [False, 1, "true"],
            "imageUrl": [None], "videoUrl": ["https://example.test/video.mp4"], "mediaRef": ["ref"],
            "reshareUrl": ["link"], "collaborators": [[]], "grant_id": ["second-grant"],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                    review.call(self.grant, WRITE, dict(self.args, **{field: value}))
        self.assertEqual(review.call(self.grant, READ, WINDOW)["posts"], [])

    def test_concurrent_identical_retries_and_conflicting_caption(self):
        barrier = Barrier(6)

        def write(caption):
            barrier.wait(timeout=5)
            try:
                return review.call(self.grant, WRITE, dict(self.args, content=caption))["post"]
            except ValidationError:
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(write, ["One", "Two"] * 3))
        post, = review.call(self.grant, READ, WINDOW)["posts"]
        self.assertEqual(results.count(post), 3)
        self.assertEqual(results.count(None), 3)
        self.assertEqual(results[::2], [results[0]] * 3)
        self.assertEqual(results[1::2], [results[1]] * 3)

    def test_bounded_cache_expiry_and_readback_failure(self):
        with patch.object(review, "_LIMIT", 1), patch("time.time", return_value=1000):
            created = review.call(self.grant, WRITE, self.args)
            self.assertEqual(created, review.call(self.grant, WRITE, self.args))
            with self.assertRaises(ValidationError):
                review.call(self.grant, WRITE, dict(self.args, requestId=str(uuid4())))
            self.assertEqual(review.call(self.grant, READ, WINDOW)["posts"], [created["post"]])
        with patch("time.time", return_value=1000 + 86401):
            self.assertEqual(review.call(self.grant, READ, WINDOW)["posts"], [])
        with patch.object(cache, "set", return_value=False), self.assertRaises(APIException):
            review.call(self.grant, WRITE, self.args)
