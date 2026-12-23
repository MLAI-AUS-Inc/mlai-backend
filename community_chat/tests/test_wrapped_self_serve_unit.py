"""MLAI Wrapped self-serve contracts that need no database."""

import argparse
import io
import unittest
from datetime import date, datetime, timezone as tz
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from django.test import SimpleTestCase
from django.urls import resolve, reverse
from rest_framework.test import APIRequestFactory

from community_chat import wrapped, wrapped_snapshot, wrapped_storage as store, wrapped_views as views
from community_chat.wrapped_models import WrappedRequest
from community_chat.wrapped_stats import WrappedPerson
from community_chat.wrapped_stats_data import _badges
from core.management.commands.run_periodic_command import Command as PeriodicCommand

from .wrapped_fixtures import FakeBucket

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 23, 1, tzinfo=tz.utc)


class WrappedStorageTests(unittest.TestCase):
    def setUp(self):
        self.bucket = FakeBucket()
        patcher = patch.object(store, "get_storage_bucket", return_value=self.bucket)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_objects_are_private_and_created_once(self):
        ref = store.put("wrapped/r/selfie/t/photo", io.BytesIO(b"one"), "image/jpeg")
        self.assertEqual(self.bucket.objects[ref["key"]].cache_control, "private, no-store")
        with self.assertRaises(Exception):
            store.put("wrapped/r/selfie/t/photo", io.BytesIO(b"two"), "image/jpeg")
        self.assertEqual(self.bucket.objects[ref["key"]].data, b"one")

    def test_links_are_pinned_to_one_generation(self):
        ref = store.put("wrapped/r/show/t/video.mp4", io.BytesIO(b"film"), "video/mp4")
        store.sign(ref, NOW)
        store.sign(ref, NOW, download_as="mlai-wrapped-2026.mp4")
        plain, download = self.bucket.signed
        self.assertEqual((plain["method"], plain["generation"], plain["expiration"]), ("GET", ref["generation"], NOW))
        self.assertNotIn("response_disposition", plain)
        self.assertEqual(download["response_disposition"], 'attachment; filename="mlai-wrapped-2026.mp4"')

    def test_upload_grant_pins_size_type_and_first_generation(self):
        grant = store.upload_grant("wrapped/r/show/t/video.mp4", size_bytes=3583, content_type="video/mp4", expiry=NOW)
        self.assertEqual(grant["upload_headers"], {
            "Content-Type": "video/mp4", "x-goog-if-generation-match": "0",
            "x-goog-content-length-range": "3583,3583",
        })
        signed = self.bucket.signed[0]
        self.assertEqual((signed["method"], signed["content_type"]), ("PUT", "video/mp4"))

    def test_a_prefix_is_emptied_without_touching_its_neighbours(self):
        for name in ("wrapped/a/selfie/1/photo", "wrapped/a/show/2/video.mp4", "wrapped/ab/selfie/1/photo"):
            store.put(name, io.BytesIO(b"x"), "image/jpeg")
        self.assertEqual(store.prefix("a"), "wrapped/a/")
        self.assertTrue(store.has_objects("wrapped/a/"))
        store.delete_prefix("wrapped/a/")
        self.assertFalse(store.has_objects("wrapped/a/"))
        self.assertEqual(self.bucket.names(), ["wrapped/ab/selfie/1/photo"])
        store.delete_prefix("wrapped/a/")

    def test_reads_refuse_oversized_objects_and_missing_ones_report_absent(self):
        ref = store.put("wrapped/r/show/t/poster.jpg", io.BytesIO(b"\xff\xd8\xff" + b"0" * 20), "image/jpeg")
        self.assertEqual(store.head(ref, 3), b"\xff\xd8\xff")
        self.assertEqual(len(store.read(ref, 100)), 23)
        with self.assertRaises(ValueError):
            store.read(ref, 10)
        self.assertEqual(store.info(ref["key"]), (ref["generation"], 23, "image/jpeg"))
        self.assertIsNone(store.info("wrapped/r/missing"))


class WrappedSnapshotTests(unittest.TestCase):
    def test_snapshot_uses_sheet_columns_without_standings_and_lists_badges_newest_first(self):
        person = WrappedPerson(
            id="p", name="Ada Lovelace", roo_earned_microroo=120_000_000, volunteer_minutes=750, coworking_days=0,
            badges=2, latest_badge="Night Owl", level=3, rank="Prompt Heckler",
            shown_badges=[
                {"id": "community.night-owl", "name": "Night Owl", "awarded_on": date(2026, 12, 1)},
                {"id": "events.first-checkin", "name": "First Check-in", "awarded_on": date(2026, 11, 20)},
            ],
        )
        user = SimpleNamespace(community_chat_profile_id="8a0f2f2e-52f0-4b63-9d0c-6c3a4a0f8f11")
        with patch.object(wrapped_snapshot, "wrapped_people", return_value=([person], {})) as people:
            stats, badges = wrapped_snapshot.member_snapshot(user, 2026, NOW)
        self.assertEqual(people.call_args.kwargs, {"scope": "members", "member_ids": [user.community_chat_profile_id]})
        self.assertEqual(stats["columns"], {
            "Roo points earned": "120", "Volunteer hours (est.)": "12.5", "Badges earned": "2",
            "Latest badge": "Night Owl", "Level": "3", "Rank": "Prompt Heckler",
        })
        self.assertEqual((stats["year"], stats["as_of"]), (2026, NOW.isoformat()))
        self.assertFalse(any("standing" in heading for heading in stats["columns"]))
        self.assertEqual(badges, [
            {"id": "community.night-owl", "name": "Night Owl", "awarded_on": "2026-12-01"},
            {"id": "events.first-checkin", "name": "First Check-in", "awarded_on": "2026-11-20"},
        ])
        self.assertEqual([card["label"] for card in wrapped_snapshot.stat_cards(stats)], list(stats["columns"]))

    def test_a_member_with_no_qualifying_record_gets_an_empty_snapshot(self):
        user = SimpleNamespace(community_chat_profile_id="8a0f2f2e-52f0-4b63-9d0c-6c3a4a0f8f11")
        with patch.object(wrapped_snapshot, "wrapped_people", return_value=([], {})):
            stats, badges = wrapped_snapshot.member_snapshot(user, 2026, NOW)
        self.assertEqual((stats["columns"], badges, wrapped_snapshot.stat_cards(stats)), ({}, [], []))
        self.assertEqual(wrapped_snapshot.stat_cards(None), [])

    def test_counted_badges_are_newest_first_and_follow_the_sharing_rule(self):
        collection = [
            {"id": "old", "name": "Old", "awarded_on": date(2026, 11, 2), "recorded_on": date(2026, 11, 2)},
            {"id": "new", "name": "New", "awarded_on": None, "recorded_on": date(2026, 12, 5)},
            {"id": "hidden", "name": "Hidden", "awarded_on": date(2026, 12, 9), "recorded_on": date(2026, 12, 9)},
            {"id": "last-year", "name": "Earlier", "awarded_on": date(2025, 12, 9), "recorded_on": date(2025, 12, 9)},
        ]
        person = SimpleNamespace(id="p", published=True, badge_collection=collection)
        visibility = {("p", "old"): True, ("p", "new"): True, ("p", "hidden"): False, ("p", "last-year"): True}
        count, latest, shown = _badges(person, 2026, visibility)
        self.assertEqual((count, latest, [key for _, _, key in shown]), (2, "New", ["new", "old"]))
        person.published = False
        self.assertEqual(_badges(person, 2026, visibility), (None, "", []))


class WrappedContractTests(SimpleTestCase):
    def test_states_match_the_documented_list(self):
        self.assertEqual(set(WrappedRequest.State.values), {
            "matching", "needs_photo", "confirm", "queued", "making", "ready", "needs_attention", "failed", "withdrawn",
        })
        self.assertEqual(set(wrapped.POLL), {"matching", "queued", "making", "needs_attention"})
        self.assertTrue(set(wrapped.OPERATOR_STATES) <= set(WrappedRequest.State.values))

    def test_consent_asks_for_each_purpose_separately(self):
        items = {item["key"]: item for item in wrapped.CONSENT["items"]}
        self.assertEqual((items["photo_match"]["required"], items["pixel_character"]["required"]), (True, False))
        self.assertIn("deleted once the video is made", items["photo_match"]["text"])
        self.assertIn("sends my photo to OpenAI", items["pixel_character"]["text"])
        self.assertIn("private until you share it", wrapped.CONSENT["notice"])
        self.assertEqual(wrapped.CONSENT["version"], wrapped.CONSENT_VERSION)

    def test_member_routes_are_the_documented_ones(self):
        base = "/api/v1/community-chat/"
        self.assertEqual(reverse("community_chat_wrapped"), base + "wrapped/")
        self.assertEqual(reverse("community_chat_wrapped_start"), base + "wrapped/start/")
        self.assertEqual(reverse("community_chat_wrapped_confirm"), base + "wrapped/confirm/")
        self.assertEqual(reverse("community_chat_wrapped_share"), base + "wrapped/share/")
        self.assertEqual(reverse("community_chat_wrapped_photo", args=[3]), base + "wrapped/photos/3/")
        self.assertIs(resolve(base + "wrapped/").func.view_class, views.WrappedView)
        self.assertEqual([hasattr(views.WrappedView, method) for method in ("get", "delete", "post")],
                         [True, True, False])
        code = "4mN0c1kq2Zx8Wb7R"
        self.assertEqual(reverse("wrapped_share_page", args=[code]), f"/wrapped/{code}")
        self.assertEqual(resolve(f"/wrapped/{code}/video.mp4").url_name, "wrapped_share_video")
        self.assertEqual(resolve(f"/wrapped/{code}/poster.jpg").url_name, "wrapped_share_poster")

    def test_polling_and_writes_spend_separate_budgets(self):
        view = views.WrappedView()
        for method, scope in (("get", "community_chat_wrapped"), ("delete", "community_chat_wrapped_write"),
                              ("post", "community_chat_wrapped_write")):
            view.request = getattr(APIRequestFactory(), method)("/x/")
            self.assertEqual(view.community_chat_throttle_scope, scope)
        from django.conf import settings
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        self.assertEqual((rates["community_chat_wrapped"], rates["community_chat_wrapped_write"]),
                         ("120/minute", "20/hour"))

    def test_members_authenticate_with_the_chat_account_session_only(self):
        from community_chat.authentication import CommunityChatAccountAuthentication
        for view in (views.WrappedView, views.WrappedStartView, views.WrappedConfirmView, views.WrappedShareView,
                     views.WrappedPhotoView):
            self.assertEqual(view.authentication_classes, (CommunityChatAccountAuthentication,))
            response = view.as_view(throttle_classes=[])(APIRequestFactory().get("/x/"), number=1)
            self.assertIn(response.status_code, (401, 403))


class WrappedWorkerDeploymentTests(unittest.TestCase):
    def test_periodic_runner_accepts_the_wrapped_worker(self):
        parser = argparse.ArgumentParser()
        PeriodicCommand().add_arguments(parser)
        self.assertEqual(parser.parse_args(["process_wrapped", "--poll-seconds", "30"]).command_name, "process_wrapped")

    def test_worker_is_opt_in_stops_with_other_writers_and_supports_external_db(self):
        worker = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["wrapped-worker"]
        self.assertEqual(worker["profiles"], ["wrapped"])
        self.assertEqual(worker["environment"]["RUN_MIGRATIONS_ON_START"], "0")
        self.assertIn("manage.py migrate --check --noinput", worker["command"])
        self.assertIn("run_periodic_command process_wrapped", worker["command"])
        self.assertIn("--health-file /tmp/mlai-wrapped.ok", worker["command"])
        self.assertIn("mlai-wrapped.ok", " ".join(worker["healthcheck"]["test"]))
        self.assertIn("wrapped-worker:", (ROOT / "docker-compose.external-db.yml").read_text())
        runtime = (ROOT / "scripts/runtime-services.sh").read_text()
        self.assertIn("wrapped_runtime_services=(wrapped-worker)", runtime)
        self.assertIn('"${wrapped_runtime_services[@]}"', runtime.split("all_runtime_writer_services=(")[1])

    def test_deploy_keeps_the_worker_draining_after_the_card_is_hidden(self):
        script = (ROOT / "deploy.sh").read_text()
        self.assertIn("read_env_value COMMUNITY_CHAT_WRAPPED_ENABLED", script)
        self.assertIn("read_env_value COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED", script)
        self.assertIn('runtime_services+=("\\${wrapped_runtime_services[@]}")', script)
        example = (ROOT / ".env.example").read_text()
        for name in ("COMMUNITY_CHAT_WRAPPED_ENABLED=false", "COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED=false",
                     "COMMUNITY_CHAT_WRAPPED_AUDIENCE=pilot", "COMMUNITY_CHAT_WRAPPED_SELFIE_RETENTION_HOURS=24"):
            self.assertIn(name, example)
