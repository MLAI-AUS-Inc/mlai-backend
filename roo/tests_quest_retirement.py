"""The retired feature has no runtime surfaces. Introduction points remain separate."""

from types import SimpleNamespace

from django.apps import apps
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase
from django.urls import NoReverseMatch, Resolver404, resolve, reverse

from data_access.registry import get_resource


class QuestRetirementTests(SimpleTestCase):
    def test_progress_endpoints_are_gone_and_first_posts_still_resolve(self):
        for suffix in ("progress/", "complete/", "U1/", "U1/connector/", "U1/connector/completed/"):
            with self.subTest(suffix=suffix), self.assertRaises(Resolver404):
                resolve(f"/api/v1/points/quests/{suffix}")
        self.assertEqual(reverse("first_post_award"), "/api/v1/points/activity/first-post-award/")
        self.assertEqual(reverse("first_post_record"), "/api/v1/points/activity/first-post/")

    def test_no_model_admin_or_data_access_resource(self):
        with self.assertRaises(LookupError):
            apps.get_model("roo", "QuestProgress")
        with self.assertRaises(NoReverseMatch):
            reverse("admin:roo_questprogress_changelist")
        self.assertIsNone(get_resource("quest_progress"))
        self.assertIsNotNone(get_resource("channel_first_posts"))

    def test_migration_only_retires_quest_state(self):
        loader = MigrationLoader(None)
        previous = loader.project_state([("roo", "0053_google_play_purchase")])
        migration = loader.get_migration("roo", "0054_retire_quest_progress")
        key = ("roo", "questprogress")
        self.assertIn(key, previous.models)

        # A schema editor without a database or SQL methods rejects any DDL.
        editor = SimpleNamespace(atomic_migration=True)
        current = migration.apply(previous.clone(), editor)
        self.assertEqual(set(current.models), set(previous.models) - {key})
        migration.unapply(previous, editor)
