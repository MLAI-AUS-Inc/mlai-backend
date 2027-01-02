"""Exercise the actual admin routes and HTTP adapter against a stateful offline queue."""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import socials
from community_chat.tests_socials_zernio import page, response
from community_chat.throttles import CommunityChatScopedThrottle
from core.models import User

ROOT = "/api/v1/community-chat/admin/socials/"
SAM, EDITOR, VIEWER = [str(UUID(int=i)) for i in range(1, 4)]
ACCOUNTS = [
    {"id": "li", "platform": "linkedin", "owner": "mlai", "profile_id": "team",
     "username": "MLAI", "label": "MLAI Page", "platform_user_id": "12",
     "organization_urn": "urn:li:organization:12", "viewers": [VIEWER], "publishers": [SAM, EDITOR]},
    {"id": "ig", "platform": "instagram", "owner": "mlai", "profile_id": "team",
     "username": "mlai", "label": "@mlai", "platform_user_id": "13", "publishers": [SAM]},
    {"id": "private", "platform": "instagram", "owner": SAM, "profile_id": "personal",
     "username": "sam", "label": "@sam", "platform_user_id": "14", "publishers": [SAM]},
]
BASE = datetime.now(timezone.utc).replace(microsecond=0)
JPEG = "https://example.org/photo.jpg"
VIDEO = "https://media.example.org/video.mp4"
RESHARE = "https://www.linkedin.com/feed/update/urn:li:activity:123456/"


def instant(days=4):
    return (BASE + timedelta(days=days)).isoformat().replace("+00:00", "Z")


class MockProvider:
    """HTTP-level double. The secondary editor changes only this queue."""

    def __init__(self):
        self.posts = {}
        self.writes = []
        self.lose_reply = self.ignore_move = self.warn = self.drop_media = False
        self.bad_identity = self.outage = ""
        self.limit_delete = self.limit_after_delete = False
        self.wrong_default = self.per_target_time = self.freeze_destination = False
        self.promoted_url = None
        self.video_seconds = 60
        self.video_audience = "PUBLIC_TO_EVERYONE"

    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        path = url.path.removeprefix("/v2/")
        method = request.method
        if path.startswith("accounts/"):
            account_id = path.split("/")[1]
            account = next(x for x in ACCOUNTS if x["id"] == account_id)
            if path.endswith("/publishing-limits"):
                media_type, = parse_qs(url.query)["mediaType"]
                assert media_type in ("video", "photo")
                return response({"platform": "tiktok", "canPostMore": True, "creator": {"nickname": "Creative Team"},
                                 "postingLimits": {"maxVideoDurationSec": self.video_seconds},
                                 "privacyLevels": [{"value": self.video_audience if media_type == "video" else "SELF_ONLY"}]})
            if path.endswith("/destinations"):
                if account_id == "fb" and not self.wrong_default:
                    return page([{"kind": "page", "id": "13", "isDefault": True}])
                if self.wrong_default or account_id == "member":
                    return page([{"kind": "member", "id": "personal", "isDefault": True}])
                return page([{"kind": "organization", "isDefault": True, "urn": account.get("organization_urn")}])
            return response({
                "id": account_id, "profileId": account["profile_id"], "platform": account["platform"],
                "username": account["username"], "status": "connected", "isEnabled": True,
                "isActive": True, "needsReconnection": False, "platformStatus": "active",
                "platformUserId": "changed" if account_id == self.bad_identity else account["platform_user_id"],
            })
        if method == "GET" and path == "posts":
            filters = parse_qs(url.query)
            account = filters["accountId"][0]
            if account == self.outage:
                return response({"error": "private provider detail"}, 502)
            rows = []
            for job in self.posts.values():
                if job["platforms"][0]["accountId"] != account:
                    continue
                if "externalId" in filters and job.get("externalId") != filters["externalId"][0]:
                    continue
                at = job["platforms"][0].get("scheduledFor") or job.get("scheduledFor")
                if at and "fromDate" in filters and not (
                    datetime.fromisoformat(filters["fromDate"][0]) <= datetime.fromisoformat(at)
                    < datetime.fromisoformat(filters["toDate"][0])
                ):
                    continue
                row = deepcopy(job)
                row["platforms"][0]["username"] = "list-only-decoration"
                rows.append(row)
            return page(rows)
        key = path.split("/")[-1]
        if method == "GET":
            if self.limit_after_delete and key not in self.posts:
                return response({}, 429)
            return response(self.posts[key]) if key in self.posts else response({}, 404)
        body = json.loads(request.body or "{}")
        self.writes.append((method, key, body))
        if method == "POST":
            assert path == "posts" and request.headers["Idempotency-Key"] == body["externalId"]
            key = "job-" + str(len(self.writes))
            target, = body["platforms"]
            profile = next(x["profile_id"] for x in ACCOUNTS if x["id"] == target["accountId"])
            assert "profileId" not in body
            target.update(id="leg-" + key, profileId=profile, status="pending", scheduledFor=None)
            self.posts[key] = dict(body, id=key, profileId=profile, status="scheduled", updatedAt=instant(0))
            if self.per_target_time:
                self.posts[key]["profileId"] = None
                target["scheduledFor"] = body["scheduledFor"]
            if self.promoted_url:
                self.posts[key]["mediaItems"][0]["url"] = self.promoted_url
            if self.drop_media:
                self.posts[key]["mediaItems"] = []
        elif method == "PATCH":
            assert "scheduledFor" in body and body.keys() <= {"scheduledFor", "metadata"}
            if not self.ignore_move:
                self.posts[key].update(body)
                if self.per_target_time and not self.freeze_destination:
                    self.posts[key]["platforms"][0]["scheduledFor"] = body["scheduledFor"]
        elif method == "DELETE":
            if self.limit_delete:
                return response({}, 429)
            del self.posts[key]
            return response({"deleted": True, "id": key})
        else:
            raise AssertionError(method)
        if self.lose_reply:
            raise requests.Timeout()
        return response({**self.posts[key], **({"warnings": ["check media"]} if self.warn else {})})


@override_settings(SOCIALS_ENABLED=True, SOCIALS_ACCOUNTS=json.dumps(ACCOUNTS),
                   SOCIALS_ZERNIO_KEYS='{"team":"fake-team","personal":"fake-personal"}')
class SocialCalendarTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("community_chat.socials_personal._check_reserved"))  # No persisted owners here.
        cache.clear()
        self.provider = MockProvider()
        self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", side_effect=self.provider.send))
        self.enterContext(patch.object(CommunityChatScopedThrottle, "allow_request", return_value=True))
        self.enterContext(patch("community_chat.admin_access.is_mlai_admin_user", return_value=True))
        self.verified = self.enterContext(patch("community_chat.admin_access.has_verified_installation", return_value=True))
        self.user = SAM
        self.payload = {"account_id": "li", "scheduled_for": instant(), "request_id": str(uuid4()), "content": "Test"}
        self.today = datetime.now(socials.MELBOURNE).date()

    def call(self, data=None, *, action="", expect=200, window=None):
        if not action and data and data.keys() & {"video_url", "collaborators", "reshare_url"}:
            action = "posts/"
        path = ROOT + action
        request = (APIRequestFactory().post(path, data, format="json") if data is not None
                   else APIRequestFactory().get(path, window or {
                       "start": self.today.isoformat(), "end": (self.today + timedelta(days=14)).isoformat()}))
        user = User(pk=UUID(self.user).int, is_active=True, community_chat_profile_id=UUID(self.user))
        force_authenticate(request, user=user)
        match = resolve(path)
        result = match.func(request, **match.kwargs)
        result.render()
        self.assertEqual(result.status_code, expect, result.data)
        self.assertEqual(result["Cache-Control"], "no-store")
        self.assertNotIn("fake-team", str(result.data))
        self.assertNotIn("externalId", str(result.data))
        return result.data

    def move(self, post, days=5, expect=200):
        return self.call({"revision": post["revision"], "scheduled_for": instant(days),
                          "account_id": post["account_id"]}, action=post["id"] + "/move/", expect=expect)

    def cancel(self, post, expect=200):
        return self.call({"revision": post["revision"], "account_id": post["account_id"]},
                         action=post["id"] + "/cancel/", expect=expect)

    @override_settings(MLAI_MCP_ENABLED=True, COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=True,
                       DEBUG=True, VALLEY_MCP_PUBLIC_BASE_URL="https://api.example.test")
    def test_offer_socials_mcp_only_to_publishers_when_enabled(self):
        self.assertEqual(self.call()["socials_mcp_url"], "https://api.example.test/mcp/socials")
        with self.settings(MLAI_MCP_ENABLED=False):
            self.assertNotIn("socials_mcp_url", self.call())
        self.user = VIEWER
        self.assertIn("socials_mcp_url", self.call())

    def test_next_slot_skips_published_today_and_queued_tomorrow_for_this_account_only(self):
        # 7 am Monday in January in Melbourne. Both UTC and local dates matter.
        now = datetime(2027, 1, 3, 20, tzinfo=timezone.utc)
        with patch.object(socials, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone: now.astimezone(zone)
            self.assertEqual(self.call(window={"next_slot": "li"})["melbourne_time"],
                             "2027-01-04T09:00:00+11:00")
            for day in (4, 5):
                self.provider.posts[f"hidden-{day}"] = {
                    "id": f"hidden-{day}", "content": "unrelated private caption",
                    "status": "scheduled" if day == 5 else "published",
                    "scheduledFor": f"2027-01-0{day}T06:00:00+11:00",
                    "platforms": [{"accountId": "li", "status": "pending" if day == 5 else "published"}],
                }
            expected = self.call(window={"next_slot": "li"})
            self.assertEqual(expected, {"scheduled_for": "2027-01-05T22:00:00Z",
                                        "melbourne_time": "2027-01-06T09:00:00+11:00"})
            result = self.call(window={"start": "2027-01-04", "end": "2027-01-07"})
            self.assertEqual(result["posts"], [])
            self.assertNotIn("private caption", str(result))
            slots = {a["id"]: a["next_available_slot"] for a in result["accounts"]}
            self.assertEqual(slots["li"], expected["melbourne_time"])
            self.assertEqual(slots["ig"], "2027-01-04T20:00:00+11:00")
            self.assertEqual(self.call(dict(self.payload, scheduled_for="2027-01-04T21:00:00+11:00"),
                                       expect=409)["error"], "day_occupied")
            self.assertFalse(self.provider.writes)

    def test_slot_search_skips_missed_peak_pages_and_exhaustion(self):
        now = datetime(2027, 1, 4, 8, 51, tzinfo=socials.MELBOURNE)
        with patch.object(socials, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone: now.astimezone(zone)
            self.assertEqual(self.call(window={"next_slot": "li"})["melbourne_time"],
                             "2027-01-05T09:00:00+11:00")
            for index in range(1, 181):
                at = (now + timedelta(days=index)).isoformat()
                self.provider.posts[str(index)] = {
                    "id": str(index), "status": "scheduled", "scheduledFor": at,
                    "platforms": [{"accountId": "li", "status": "pending"}],
                }
                if index == 41:
                    self.assertEqual(self.call(window={"next_slot": "li"})["melbourne_time"],
                                     "2027-02-15T09:00:00+11:00")
            self.assertEqual(self.call(window={"next_slot": "li"}, expect=409)["error"], "no_slot")
            self.assertFalse(self.provider.writes)

    def test_slot_request_fails_closed_for_other_owner_unknown_queue_and_bad_identity(self):
        self.user = EDITOR
        self.call(window={"next_slot": "private"}, expect=403)
        self.provider.outage = "li"
        self.call(window={"next_slot": "li"}, expect=503)
        self.provider.outage = ""
        self.provider.bad_identity = "li"
        self.call(window={"next_slot": "li"}, expect=503)
        self.provider.bad_identity = ""
        self.provider.posts["bad"] = {"id": "bad", "status": "scheduled",
                                      "platforms": [{"accountId": "li", "status": "pending"}]}
        self.call(window={"next_slot": "li"}, expect=503)
        self.call(self.payload, expect=503)
        self.assertFalse(self.provider.writes)

    def test_local_dst_boundary_and_different_utc_days(self):
        from community_chat.socials_slots import PEAK_HOURS, first_free, midnight

        self.assertEqual(set(PEAK_HOURS), set(socials.PLATFORMS))
        for day, hours, offset in (("2027-04-04", 25, 10), ("2027-10-03", 23, 11)):
            start = datetime.fromisoformat(day).date()
            a, b = midnight(start), midnight(start + timedelta(days=1))
            self.assertEqual(b - a, timedelta(hours=hours))
            peak = first_free("instagram", set(), a, b, a)
            self.assertEqual(peak.hour, 20 - offset)
            self.assertEqual(peak.astimezone(socials.MELBOURNE).date(), start)
            self.assertIsNone(first_free("instagram", {start}, a, b, a))
            self.assertEqual(first_free("instagram", set(), a, b, peak - socials.LEAD), peak)
            self.assertIsNone(first_free("instagram", set(), a, b, peak - socials.LEAD + timedelta(seconds=1)))
        day = self.today + timedelta(days=4)
        start = midnight(day)
        self.call(dict(self.payload, scheduled_for=start.isoformat()))
        extra = dict(self.payload, request_id=str(uuid4()))
        self.call(dict(extra, scheduled_for=(start + timedelta(hours=20)).isoformat()), expect=409)
        self.call(dict(extra, scheduled_for=midnight(day + timedelta(days=1)).isoformat()))

    def test_emergency_is_explicit_verified_and_does_not_authorise_further_posts(self):
        original = self.call(self.payload)["post"]
        self.user = EDITOR
        duplicate = dict(self.payload, request_id=str(uuid4()), content="Emergency in caption")
        for flag in ("true", "false", 1, 0, None, [], {}):
            self.call(dict(duplicate, emergency=flag), expect=400)
        self.assertEqual(self.call(duplicate, expect=409)["error"], "day_occupied")
        self.call(dict(duplicate, emergency=False), expect=409)
        alert = dict(duplicate, emergency=True)
        second = self.call(alert)["post"]
        self.assertTrue(second["emergency"])
        self.assertEqual(self.provider.posts[second["id"]]["metadata"], {"mlaiEmergency": True})
        self.assertEqual(self.call(alert)["post"], second)
        self.assertEqual(self.call(self.payload)["post"], original)
        self.call(duplicate, expect=503)
        self.cancel(original)
        self.call(dict(self.payload, request_id=str(uuid4())), expect=409)
        self.assertEqual(len(self.provider.writes), 3)
        self.provider.posts[second["id"]]["metadata"].clear()
        self.assertEqual(self.call(alert, expect=503)["error"], "unverified")
        self.cancel(second, expect=409)

    def test_move_requires_fresh_override_and_releases_old_day(self):
        first = self.call(self.payload)["post"]
        second = self.call(dict(self.payload, request_id=str(uuid4()), scheduled_for=instant(5)))["post"]
        raw = self.provider.posts[second["id"]]
        raw["metadata"] = {"unrelated": "keep me"}
        second = next(p for p in self.call()["posts"] if p["id"] == second["id"])
        self.assertNotIn("keep me", str(second))
        change = {"revision": second["revision"], "account_id": "li", "scheduled_for": instant()}
        route = second["id"] + "/move/"
        self.call(dict(change, emergency=1), action=route, expect=400)
        self.assertEqual(self.call(change, action=route, expect=409)["error"], "day_occupied")
        moved = self.call(dict(change, emergency=True), action=route)["post"]
        self.assertTrue(moved["emergency"])
        self.assertEqual(raw["metadata"], {"unrelated": "keep me", "mlaiEmergency": True})
        self.move(moved, days=4, expect=409)
        self.call(dict(self.payload, request_id=str(uuid4()), scheduled_for=instant(5)))
        self.cancel(first)
        restored = self.move(moved, days=4)["post"]
        self.assertFalse(restored.get("emergency"))
        self.assertEqual(raw["metadata"]["unrelated"], "keep me")

    def test_concurrent_claim_blocks_create_and_move_and_allows_independent_destination(self):
        grant = socials._configured_destinations()["li"]
        other = self.call(dict(self.payload, scheduled_for=instant(5)))["post"]
        with socials.day_claim(grant, socials._instant(instant())):
            self.call(dict(self.payload, request_id=str(uuid4())), expect=409)
            self.move(other, days=4, expect=409)
            self.call(dict(self.payload, account_id="ig", image_url=JPEG))
        self.move(other, days=4)
        self.assertEqual(len(self.provider.writes), 3)

    def test_shared_lease_rejects_a_busy_day_and_holds_uncertain_writes(self):
        backend = Mock(spec=socials.RedisCache)
        backend.make_and_validate_key.return_value = "scoped-day"
        client = backend._cache.get_client.return_value
        lock = client.lock.return_value
        with patch.object(socials, "caches", {"default": backend}):
            lock.acquire.return_value = False
            self.call(self.payload, expect=409)
            backend._cache.get_client.assert_called_once_with("scoped-day", write=True)
            client.lock.assert_called_once_with("scoped-day", timeout=180, blocking=False)
            lock.release.assert_not_called()
            lock.acquire.side_effect = TimeoutError()
            self.call(self.payload, expect=503)
            self.assertFalse(self.provider.writes)
            lock.acquire.side_effect = None
            lock.acquire.return_value = True
            self.call(self.payload)
            lock.release.assert_called_once_with()
            self.provider.warn = True
            next_day = dict(self.payload, request_id=str(uuid4()), scheduled_for=instant(5))
            self.assertEqual(self.call(next_day, expect=503)["error"], "unverified")
            lock.release.assert_called_once_with()

    def test_permissions_are_rechecked_after_the_day_lookup(self):
        original = self.call(self.payload)["post"]
        with patch("community_chat.admin_access.is_mlai_admin_user", return_value=True) as active:
            def revoke(*args, **kwargs):
                active.return_value = False
                return []

            with patch.object(socials.ZernioClient, "list_posts", side_effect=revoke):
                self.call(dict(self.payload, request_id=str(uuid4()), scheduled_for=instant(5)), expect=403)
                active.return_value = True
                self.move(original, days=5, expect=403)
                active.return_value = True
                self.call(window={"next_slot": "li"}, expect=403)
        self.assertEqual(len(self.provider.writes), 1)

    def test_provider_overrides_failed_jobs_and_personal_separation(self):
        data = dict(self.payload, account_id="ig", image_url=JPEG)
        self.provider.posts["external"] = {
            "id": "external", "status": "scheduled", "scheduledFor": instant(6),
            "platforms": [{"accountId": "ig", "status": "pending", "scheduledFor": instant()}],
        }
        self.call(data, expect=409)
        self.call(dict(data, account_id="private"))
        self.call(dict(data, scheduled_for=instant(6), request_id=str(uuid4())))
        self.provider.posts["external"]["status"] = "failed"
        self.provider.posts["external"]["platforms"][0]["status"] = "failed"
        self.call(data)

    def test_both_directions_move_then_cancel_preserves_ids_for_both_networks(self):
        for account in ("li", "ig"):
            with self.subTest(account=account):
                # The live Instagram response repeats the effective time at both levels.
                self.provider.per_target_time = account == "ig"
                post = self.call({**self.payload, "account_id": account, "image_url": JPEG})["post"]
                key = post["id"]
                self.assertTrue(self.move(self.call()["posts"][0])["confirmed"])
                self.assertEqual(self.provider.posts[key]["scheduledFor"], instant(5))
                self.assertEqual(self.provider.posts[key]["mediaItems"][0]["url"], JPEG)
                self.provider.posts[key]["scheduledFor"] = instant(6)
                if self.provider.per_target_time:
                    self.provider.posts[key]["platforms"][0]["scheduledFor"] = instant(6)
                inbound, = self.call()["posts"]
                self.assertEqual(inbound["scheduled_for"], instant(6))
                self.assertEqual(inbound["id"], key)
                self.assertTrue(self.cancel(inbound)["confirmed"])
                self.assertEqual(self.call()["posts"], [])
        self.assertEqual([w[0] for w in self.provider.writes], ["POST", "PATCH", "DELETE"] * 2)

    def test_x_distinct_owners_move_both_ways_and_cancel(self):
        rows = [dict(ACCOUNTS[1], platform="twitter", publishers=[SAM, EDITOR]),
                dict(ACCOUNTS[2], platform="twitter")]
        window = {"start": self.today.isoformat(), "end": (self.today + timedelta(days=14)).isoformat(),
                  "include_x": "1"}
        with patch(__name__ + ".ACCOUNTS", rows), override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            self.call(dict(self.payload, account_id="ig", content="a" * 281), expect=400)
            self.assertFalse(self.provider.writes)
            for account in ("ig", "private"):
                post = self.call(dict(self.payload, account_id=account, content="a" * 280))["post"]
                raw = self.provider.posts[post["id"]]
                self.assertEqual(raw["platforms"][0]["platform"], "twitter")
                self.assertEqual(raw["platforms"][0]["accountId"], account)
                self.assertNotIn("publishNow", raw)
                self.move(post)
                self.assertEqual(raw["scheduledFor"], instant(5))
                raw["scheduledFor"] = instant(6)
            result = self.call(window=window)
            self.assertEqual([a["owner"] for a in result["accounts"]], ["mlai", "personal"])
            shared, personal = result["posts"]
            self.user = EDITOR
            self.assertEqual(self.call(window=window)["posts"], [shared])
            self.cancel(personal, expect=403)
            self.user = SAM
            for item in (shared, personal):
                self.assertEqual(item["scheduled_for"], instant(6))
                self.assertTrue(self.cancel(item)["confirmed"])
            self.assertFalse(self.provider.posts)

    def test_x_compatibility_and_permalinks(self):
        rows = [ACCOUNTS[0], dict(ACCOUNTS[1], platform="twitter")]
        with patch(__name__ + ".ACCOUNTS", rows), override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            self.assertEqual([a["platform"] for a in self.call()["accounts"]], ["linkedin"])
        for host in ("x.com", "twitter.com"):
            link = f"https://{host}/example/status/42"
            self.assertEqual(socials._permalink(link, "twitter"), link)
            self.assertIsNone(socials._permalink(f"https://{host}.invalid/", "twitter"))

    def test_youtube_requires_video_and_title_and_verifies_the_saved_audience(self):
        rows = [ACCOUNTS[0], dict(ACCOUNTS[1], id="yt", platform="youtube")]
        with patch(__name__ + ".ACCOUNTS", rows), override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            self.assertEqual([a["id"] for a in self.call()["accounts"]], ["li"])
            window = {"start": self.today.isoformat(), "end": (self.today + timedelta(days=14)).isoformat(),
                      "include_youtube": "1"}
            self.assertEqual([a["id"] for a in self.call(window=window)["accounts"]], ["li", "yt"])
            body = dict(self.payload, account_id="yt", youtube_title="A short video")
            self.call(body, expect=400)
            self.call(dict(body, image_url=JPEG), expect=400)
            for bad in ("", None, "x" * 101, "a<b", "title\ntext"):
                self.call(dict(body, video_url=VIDEO, youtube_title=bad), expect=400)
            self.call(dict(body, account_id="li", video_url=VIDEO), expect=400)
            self.assertFalse(self.provider.writes)
            body["video_url"] = VIDEO
            post = self.call(body)["post"]
            self.assertEqual(post["youtube_title"], "A short video")
            raw = self.provider.posts[post["id"]]
            opts = raw["platforms"][0]["platformOptions"]
            self.assertEqual(opts, {"title": "A short video", "visibility": "public", "madeForKids": False})
            self.assertEqual(self.call(body)["post"]["id"], post["id"])
            self.assertEqual(self.call(window=window)["posts"], [post])
            opts["visibility"] = "private"
            self.assertFalse(self.call(window=window)["posts"][0]["can_edit"])
            self.call(body, expect=503)
            self.assertEqual(len(self.provider.writes), 1)

    def test_only_explicitly_listed_external_youtube_jobs_are_visible_and_never_editable(self):
        rows = [dict(ACCOUNTS[1], id="yt", platform="youtube", readonly_post_ids=["job-1"])]
        with patch(__name__ + ".ACCOUNTS", rows), override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            window = {"start": self.today.isoformat(), "end": (self.today + timedelta(days=14)).isoformat(),
                      "include_youtube": "1"}
            self.call(dict(self.payload, account_id="yt", youtube_title="My video", video_url=VIDEO))
            raw = self.provider.posts["job-1"]
            raw["externalId"] = "external"
            self.provider.posts["other"] = dict(raw, id="other")
            post, = self.call(window=window)["posts"]
            self.assertTrue(post["imported"])
            self.assertFalse(post["can_edit"])
            self.assertEqual(post["id"], "job-1")
            self.move(post, expect=409)
            self.cancel(post, expect=409)
            self.assertEqual(len(self.provider.writes), 1)
            raw["platforms"][0]["profileId"] = "wrong"
            self.assertEqual(self.call(window=window)["posts"], [])
            self.assertFalse(self.call(window=window)["accounts"][0]["available"])

    def test_page_and_tiktok_are_mlai_only_and_recheck_before_writing(self):
        rows = [dict(ACCOUNTS[1], id="fb", platform="facebook", platform_user_id="123:page:13"), dict(ACCOUNTS[1], id="tt", platform="tiktok")]
        with patch(__name__ + ".ACCOUNTS", rows), override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            fb = dict(self.payload, account_id="fb")
            self.provider.wrong_default = True
            self.call(fb, expect=503)
            self.provider.wrong_default = False
            tt = dict(self.payload, account_id="tt", image_url=JPEG, audience="SELF_ONLY", own_brand=True)
            self.call(tt, expect=400)
            self.call(dict(tt, consent=True, audience="PUBLIC_TO_EVERYONE"), expect=400)
            self.assertFalse(self.provider.writes)
            for body in (fb, dict(tt, consent=True)):
                post = self.call(body)["post"]
                raw = self.provider.posts[post["id"]]
                options = raw["platforms"][0]["platformOptions"]
                if body is fb:
                    self.assertEqual(options, {"pageId": "13"})
                else:
                    self.assertEqual(options["privacyLevel"], "SELF_ONLY")
                    self.assertTrue(options["expressConsentGiven"])
                self.move(post)
                raw["scheduledFor"] = instant(6)
                inbound, = self.call()["posts"]
                self.assertEqual(inbound["scheduled_for"], instant(6))
                self.cancel(inbound)
        for row in rows:
            with override_settings(SOCIALS_ACCOUNTS=json.dumps([dict(row, owner=SAM)])):
                self.call(expect=403)

    def test_calendar_services_independently_recheck_admin(self):
        actor = User(pk=1, is_active=True, community_chat_profile_id=UUID(SAM))
        with patch("community_chat.admin_access.is_mlai_admin_user", return_value=False):
            with self.assertRaises(socials.AdminError):
                socials.calendar(actor, "2026-11-01", "2026-11-02")
            with self.assertRaises(socials.AdminError):
                socials.write(actor, self.payload)
        self.assertFalse(self.provider.writes)

    def test_video_to_eight_destinations_and_personal_linkedin_isolation(self):
        rows = ACCOUNTS + [
            dict(ACCOUNTS[1], id="fb", platform="facebook", platform_user_id="123:page:13"),
            dict(ACCOUNTS[1], id="tt", platform="tiktok"),
            dict(ACCOUNTS[1], id="x", platform="twitter"),
            dict(ACCOUNTS[2], id="private-x", platform="twitter"),
            dict(ACCOUNTS[2], id="member", platform="linkedin"),
        ]
        window = {"start": self.today.isoformat(), "end": (self.today + timedelta(days=14)).isoformat(),
                  "include_x": "1"}
        with patch(__name__ + ".ACCOUNTS", rows), override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            accounts = self.call(window=window)["accounts"]
            self.assertEqual(len(accounts), 8)
            self.assertTrue(all(a["supports_video"] and a["can_publish"] for a in accounts))
            self.assertEqual(accounts[1]["username"], "mlai")
            for row in rows:
                data = dict(self.payload, account_id=row["id"], video_url=VIDEO, content="@sam hello")
                if row["platform"] == "tiktok":
                    data.update(consent=True, own_brand=False, audience="PUBLIC_TO_EVERYONE", duration_seconds=23.4)
                post = self.call(data)["post"]
                self.assertEqual(post["media_type"], "video")
                self.assertNotIn(VIDEO, str(post))
                raw = self.provider.posts[post["id"]]
                self.assertEqual(raw["mediaItems"], [{"type": "video", "url": VIDEO}])
                leg, = raw["platforms"]
                self.assertEqual(leg["accountId"], row["id"])
                if row["id"] == "fb":
                    self.assertEqual(leg["platformOptions"], {"pageId": "13"})
                if row["id"] == "member":
                    self.assertNotIn("platformOptions", leg)
                self.assertTrue(self.move(post)["confirmed"])
            posts = self.call(window=window)["posts"]
            self.assertEqual(len(posts), 8)
            self.user = EDITOR
            self.assertCountEqual([p["account_id"] for p in self.call(window=window)["posts"]],
                                  ["li", "ig", "fb", "tt", "x"])
            self.cancel(posts[-1], expect=403)
            self.user = SAM
            for post in posts:
                self.cancel(post)
            self.call(dict(self.payload, account_id="member", reshare_url=RESHARE), expect=400)
        with override_settings(SOCIALS_ACCOUNTS=json.dumps(rows + [dict(rows[1], id="extra")])):
            self.call(expect=403)

    def test_media_and_destination_mistakes_never_fall_back_to_text(self):
        for fields in (
            {"video_url": ""}, {"video_url": None}, {"video_url": "https://youtube.com/shorts/example"},
            {"video_url": "http://example.org/a.mp4"}, {"video_url": "https://127.0.0.1/video.mp4"},
            {"video_url": "https://example.org/a.mov.exe"}, {"image_url": VIDEO}, {"video_url": JPEG},
            {"video_url": VIDEO, "image_url": JPEG}, {"videoUrl": VIDEO},
            {"reshare_url": RESHARE, "video_url": VIDEO}, {"reshare_url": RESHARE, "image_url": JPEG},
            {"reshare_url": "urn:li:organization:33"}, {"reshare_url": "https://linkedin.com/in/author"},
            {"reshare_url": "https://linkedin.com.invalid/feed/update/urn:li:share:1"},
            {"reshare_url": "https://linkedin.com@invalid.org/feed/update/urn:li:share:1"},
            {"account_id": "ig", "reshare_url": RESHARE}, {"video_url": VIDEO, "collaborators": ["sam"]},
            {"video_url": VIDEO, "audience": "SELF_ONLY"}, {"video_url": VIDEO, "duration_seconds": 12},
        ):
            with self.subTest(fields=fields):
                self.call({**self.payload, **fields}, expect=400)
        self.assertFalse(self.provider.writes)

    def test_instagram_invites_and_typed_media_survive_moves_and_bind_revisions(self):
        data = dict(self.payload, account_id="ig", video_url=VIDEO, collaborators=["@Sam", "other.handle"])
        for invalid in ("sam", [], ["@mlai"], ["a", "@A"], ["x", "y", "z", "a"], ["x..y"],
                        ["bad-user"], ["trailing."], ["u" * 31], ["@@"], [None]):
            self.call(dict(data, collaborators=invalid), expect=400)
        self.assertFalse(self.provider.writes)
        post = self.call(data)["post"]
        self.assertEqual(post["collaborators"], ["sam", "other.handle"])
        raw = self.provider.posts[post["id"]]
        options = raw["platforms"][0]["platformOptions"]
        self.assertEqual(options, {"collaborators": post["collaborators"]})
        for changed in (
            dict(data, collaborators=["other"]), dict(data, video_url="https://example.org/other.mp4"),
            dict(self.payload, account_id="ig", video_url=VIDEO),
        ):
            self.assertEqual(self.call(changed, expect=503)["error"], "unverified")
        for field, change in (("type", "image"), ("url", "https://example.org/other.mp4")):
            item = raw["mediaItems"][0]
            original = item[field]
            item[field] = change
            self.call(data, expect=503)
            self.move(post, expect=409)
            item[field] = original
        options["collaborators"] = ["someone_else"]
        self.call(data, expect=503)
        self.cancel(post, expect=409)
        self.assertEqual(len(self.provider.writes), 1)
        latest, = self.call()["posts"]
        self.assertEqual(latest["collaborators"], ["someone_else"])
        moved = self.move(latest)["post"]
        self.assertEqual(moved["collaborators"], ["someone_else"])
        self.cancel(moved)
        photo = self.call(dict(self.payload, account_id="ig", image_url=JPEG, collaborators=["sam"]))["post"]
        self.assertEqual((photo["media_type"], photo["collaborators"]), ("image", ["sam"]))

    def test_dropped_instagram_invitation_does_not_look_like_a_successful_collaboration(self):
        data = dict(self.payload, account_id="ig", video_url=VIDEO, collaborators=["sam"])
        job = self.call(data)["post"]
        raw = self.provider.posts[job["id"]]
        leg = raw["platforms"][0]
        leg["platformOptions"]["droppedCollaborators"] = [{"username": "sam", "reason": "provider detail"}]
        self.call(data, expect=503)
        raw["status"] = "published"
        leg.update(status="published", platformPostId="reel")
        row, = self.call()["posts"]
        self.assertEqual(row["status"], "published")
        self.assertTrue(row["invitation_failed"])
        self.assertEqual(row["dropped_collaborators"], ["sam"])
        self.assertNotIn("provider detail", str(row))

    def test_linkedin_page_reshare_without_text_and_with_commentary(self):
        for ref, text in (
            (RESHARE + "?utm_source=share", ""), ("urn:li:share:123", "Thanks"),
            ("urn:li:ugcPost:123", ""), ("urn:li:groupPost:456-123", ""),
            ("https://linkedin.com/posts/sam_example-activity-123-abCD/", "Read this"),
        ):
            data = dict(self.payload, request_id=str(uuid4()), reshare_url=ref, content=text)
            if not text:
                del data["content"]
            post = self.call(data)["post"]
            clean = ref.split("?")[0]
            self.assertEqual(post["reshare_url"], clean)
            self.assertEqual(post["content"], text)
            raw = self.provider.posts[post["id"]]
            self.assertNotIn("mediaItems", raw)
            self.assertEqual("content" in raw, bool(text))
            options = raw["platforms"][0]["platformOptions"]
            self.assertEqual(options, {"organizationUrn": "urn:li:organization:12", "reshareUrl": clean})
            options.pop("reshareUrl")
            self.call(data, expect=503)
            self.move(post, expect=409)
            options["reshareUrl"] = clean
            self.cancel(self.move(post)["post"])

    def test_tiktok_video_rechecks_separate_limits_disclosure_and_consent(self):
        rows = [dict(ACCOUNTS[1], id="tt", platform="tiktok")]
        data = dict(self.payload, account_id="tt", video_url=VIDEO, audience="PUBLIC_TO_EVERYONE",
                    consent=True, own_brand=True, duration_seconds=60, content="a" * 100 + " #MLAI")
        with patch(__name__ + ".ACCOUNTS", rows), override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            account, = self.call()["accounts"]
            self.assertEqual(account["video_audiences"], ["PUBLIC_TO_EVERYONE"])
            self.assertEqual(account["audiences"], ["SELF_ONLY"])
            self.assertEqual(account["max_video_seconds"], 60)
            for field in ("duration_seconds", "consent", "own_brand", "audience"):
                self.call({k: v for k, v in data.items() if k != field}, expect=400)
            for fields in ({"duration_seconds": True}, {"duration_seconds": -1}, {"duration_seconds": 60.1},
                           {"consent": False}, {"own_brand": "no"}, {"audience": "SELF_ONLY"},
                           {"content": "a" * 2201}, {"brandPartnerPromote": True}):
                self.call({**data, **fields}, expect=400)
            self.provider.video_audience = "SELF_ONLY"
            self.call(data, expect=400)
            self.provider.video_audience = "PUBLIC_TO_EVERYONE"
            self.provider.video_seconds = 59
            self.call(data, expect=400)
            self.provider.video_seconds = None
            account, = self.call()["accounts"]
            self.assertEqual(account["video_audiences"], [])
            self.assertNotIn("max_video_seconds", account)
            self.assertEqual(account["audiences"], ["SELF_ONLY"])
            self.call(data, expect=503)
            self.assertFalse(self.provider.writes)
            self.provider.video_seconds = 60
            post = self.call(data)["post"]
            options = self.provider.posts[post["id"]]["platforms"][0]["platformOptions"]
            self.assertEqual(options, {"privacyLevel": data["audience"], "allowComment": False,
                                       "allowDuet": False, "allowStitch": False,
                                       "commercialContentType": "brand_organic", "contentPreviewConfirmed": True,
                                       "expressConsentGiven": True})
            for field in list(options):
                original = options.pop(field)
                self.call(data, expect=503)
                options[field] = original
            options["draft"] = True
            self.call(data, expect=503)
            self.assertEqual(len(self.provider.writes), 1)

    def test_probe_and_writes_denied_without_verified_device(self):
        self.verified.return_value = False
        self.call(expect=403)
        self.call(self.payload, expect=403)
        self.assertFalse(self.provider.writes)

    def test_all_current_members_share_jobs_but_never_private_or_unrelated_jobs(self):
        private = self.call({**self.payload, "account_id": "private", "image_url": JPEG})["post"]
        self.user = EDITOR
        self.assertEqual([a["id"] for a in self.call()["accounts"]], ["li", "ig"])
        self.move(private, expect=403)
        shared = self.call(self.payload)["post"]
        self.provider.posts["outside"] = dict(self.provider.posts[shared["id"]], id="outside", externalId=None)
        self.user = VIEWER
        rows = self.call()["posts"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["can_edit"])
        self.user = str(uuid4())
        self.assertEqual(self.call()["posts"], rows)
        self.cancel(shared)
        self.call(dict(self.payload, account_id="private", image_url=JPEG), expect=403)
        self.cancel(private, expect=403)
        self.assertEqual(self.call()["posts"], [])

    def test_foreign_post_cannot_be_changed_even_with_valid_revision(self):
        post = self.call(self.payload)["post"]
        raw = self.provider.posts[post["id"]]
        raw["externalId"] = "other-app"
        self.cancel(post, expect=409)
        self.assertEqual(self.call()["posts"], [])
        self.assertEqual(len(self.provider.writes), 1)

    def test_unsupported_platform_or_shared_private_credentials_fail_closed(self):
        with override_settings(SOCIALS_ACCOUNTS=json.dumps([{**ACCOUNTS[0], "platform": "x"}])):
            self.call(expect=403)
        with override_settings(SOCIALS_ZERNIO_KEYS='{"team":"same","personal":"same"}'):
            self.call(expect=403)
        with override_settings(SOCIALS_ENABLED=False):
            self.call(expect=403)

    def test_dropped_reply_is_reconciled_and_retry_cannot_create_a_duplicate(self):
        self.provider.lose_reply = True
        post = self.call(self.payload)["post"]
        self.assertEqual(self.call(self.payload)["post"]["id"], post["id"])
        self.assertEqual(self.move(post)["post"]["scheduled_for"], instant(5))
        self.assertEqual(len(self.provider.writes), 2)

    def test_default_switch_to_personal_blocks_page_scheduling(self):
        self.provider.wrong_default = True
        self.call(self.payload, expect=503)
        self.assertFalse(self.call()["accounts"][0]["can_publish"])
        self.assertFalse(self.provider.writes)

    def test_echoed_time_and_null_post_profile_use_verified_single_destination(self):
        self.provider.per_target_time = True
        posted = self.call(self.payload)["post"]
        self.assertTrue(posted["can_edit"])
        raw = self.provider.posts[posted["id"]]
        grant = socials.destinations_for(User(community_chat_profile_id=UUID(SAM)))["li"]
        for invalid in ({"profileId": "other"}, {"platforms": [dict(raw["platforms"][0], profileId=None)]}):
            with self.assertRaises(socials.CalendarError):
                socials._snapshot(grant, {**raw, **invalid})
        self.assertTrue(self.cancel(posted)["confirmed"])

    def test_divergent_destination_time_prevents_confirming_a_move(self):
        self.provider.per_target_time = self.provider.freeze_destination = True
        post = self.call(self.payload)["post"]
        self.assertEqual(self.move(post, expect=503)["error"], "unverified")
        self.assertFalse(self.call()["posts"][0]["can_edit"])
        self.assertEqual(len(self.provider.writes), 2)

    def test_provider_promotes_only_the_same_uploaded_video_on_create_and_replay(self):
        source = "https://media.zernio.com/temp/123_foo-bar.mp4"
        saved = "https://media.zernio.com/media/123_foo-bar.mp4"
        data = dict(self.payload, video_url=source)
        self.provider.promoted_url = saved
        post = self.call(data)["post"]
        self.assertEqual(post["media_type"], "video")
        self.assertEqual(self.call(data)["post"]["id"], post["id"])
        self.assertEqual(self.call(dict(data, video_url=saved))["post"]["id"], post["id"])
        item, = self.provider.posts[post["id"]]["mediaItems"]
        for changed in (saved + "?other", saved.replace("123", "124"), saved.replace("/media/", "/new/"),
                        saved.replace("zernio.com/", "zernio.com.example.org/"), saved.replace(".mp4", ".jpg")):
            with self.subTest(changed=changed):
                item["url"] = changed
                self.assertEqual(self.call(data, expect=503)["error"], "unverified")
        item["url"] = source
        self.call(dict(data, video_url=saved), expect=503)
        item["url"] = saved
        self.call(dict(data, video_url=source.replace("zernio.com", "example.org")), expect=503)
        item["type"] = "image"
        self.call(data, expect=503)
        self.assertEqual(len(self.provider.writes), 1)

    def test_unverified_response_or_original_media_changed(self):
        self.provider.warn = True
        self.assertEqual(self.call(self.payload, expect=503)["error"], "unverified")
        self.provider.warn = False
        self.call({**self.payload, "image_url": JPEG}, expect=503)
        self.provider.drop_media = True
        self.call({**self.payload, "account_id": "ig", "image_url": JPEG}, expect=503)
        self.assertEqual(len(self.provider.writes), 2)

    def test_throttled_delete_leaves_job_and_never_reports_success(self):
        post = self.call(self.payload)["post"]
        self.provider.limit_delete = True
        self.assertEqual(self.cancel(post, expect=429)["error"], "rate_limited")
        self.assertIn(post["id"], self.provider.posts)
        self.assertEqual([w[0] for w in self.provider.writes], ["POST", "DELETE"])

    def test_throttled_read_after_delete_is_unverified_and_does_not_resubmit(self):
        post = self.call(self.payload)["post"]
        self.provider.limit_after_delete = True
        self.assertEqual(self.cancel(post, expect=503)["error"], "unverified")
        self.assertFalse(self.provider.posts)
        self.assertEqual([w[0] for w in self.provider.writes], ["POST", "DELETE"])

    def test_failed_time_readback_and_concurrent_revision(self):
        post = self.call(self.payload)["post"]
        self.provider.ignore_move = True
        self.assertEqual(self.move(post, expect=503)["error"], "unverified")
        self.cancel(post, expect=409)
        self.assertEqual(len(self.provider.writes), 2)

    def test_remote_edit_blocks_stale_moves_and_cancellations(self):
        post = self.call(self.payload)["post"]
        raw = self.provider.posts[post["id"]]
        raw["content"] = "Edited externally"
        self.move(post, expect=409)
        self.cancel(post, expect=409)
        raw["platforms"][0]["scheduledFor"] = instant(7)
        latest = self.call()["posts"][0]
        self.assertFalse(latest["can_edit"])
        self.cancel(latest, expect=409)
        self.assertEqual(len(self.provider.writes), 1)

    def test_mismatched_organisation_or_extra_destination_withholds_data(self):
        post = self.call(self.payload)["post"]
        raw = self.provider.posts[post["id"]]
        raw["platforms"][0]["platformOptions"]["organizationUrn"] = "urn:li:organization:99"
        self.move(post, expect=409)
        self.assertFalse(self.call()["accounts"][0]["available"])
        raw["platforms"].append(dict(raw["platforms"][0]))
        self.cancel(post, expect=409)

    def test_published_requires_network_evidence_and_a_safe_link(self):
        post = self.call(self.payload)["post"]
        raw = self.provider.posts[post["id"]]
        raw["status"] = "published"
        leg = raw["platforms"][0]
        leg.update(status="published", platformPostUrl="https://linkedin.com.attacker.test/")
        self.assertEqual(self.call()["posts"][0]["status"], "unknown")
        leg["platformPostId"] = "urn:li:share:12"
        posted = self.call()["posts"][0]
        self.assertEqual(posted["status"], "published")
        self.assertIsNone(posted["url"])
        self.cancel(posted, expect=409)

    def test_partial_outage_and_changed_handle_are_not_empty_healthy_days(self):
        self.provider.outage = "ig"
        self.provider.bad_identity = "li"
        self.assertEqual([a["available"] for a in self.call()["accounts"]], [False, False, True])
        self.call(self.payload, expect=503)
        self.assertFalse(self.provider.writes)

    def test_time_and_url_validation_happens_before_submission(self):
        for when in (instant(-1), instant(181), "2027-07-02T17:00:00", "xyz", None):
            self.call({**self.payload, "scheduled_for": when}, expect=400)
        for image in ("https://127.0.0.1/a.jpeg", "http://example.org/a.jpg",
                      "https://a:b@example.org/image.jpg", "", "https://example.org/video.mov"):
            self.call({**self.payload, "account_id": "ig", "image_url": image}, expect=400)
        self.assertFalse(self.provider.writes)
        self.call(window={"start": "2026-01-01", "end": "2026-04-01"}, expect=400)

    def test_calendar_window_dst_and_outbound_move_across_periods(self):
        start, end = socials._window("2026-10-04", "2026-10-05")
        self.assertEqual(end-start, timedelta(hours=23))
        start, end = socials._window("2026-04-05", "2026-04-06")
        self.assertEqual(end-start, timedelta(hours=25))
        post = self.call(self.payload)["post"]
        self.provider.posts[post["id"]]["scheduledFor"] = instant(30)
        self.assertEqual(self.call()["posts"], [])
