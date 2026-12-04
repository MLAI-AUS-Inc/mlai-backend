"""Database-free contracts for the badge catalogue, its registry and tracks."""

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from community_chat.admin_member_progress_data import BADGE_TRACKS
from community_chat.volunteer.badges import catalogue
from community_chat.volunteer.badges.catalogue import (
    AUDIENCES, MODES, CatalogueError, badge_catalogue, load_entries, normalise, validation_errors,
)
from community_chat.volunteer.badges.rules import REGISTRY
from community_chat.volunteer.profile_progression import badge_catalogue as reexported


def entry(**fields):
    row = dict(id="test.badge", name="Test badge", track="Engineering", criterion="Does a test thing",
               reveal_band="bronze")
    row.update(fields)
    return row


def rule(rule_id, *badge_ids, backfill_only=False):
    return SimpleNamespace(id=rule_id, version=1, badge_ids=badge_ids, backfill_only=backfill_only)


class CatalogueFileContractTests(SimpleTestCase):
    """The checked-in catalogue passes every strict check at this build step."""

    def test_checked_in_catalogue_is_valid(self):
        self.assertEqual(validation_errors(), [])

    def test_every_track_is_mapped(self):
        for badge in badge_catalogue().values():
            self.assertIn(badge["track"], BADGE_TRACKS, badge["id"])

    def test_every_registered_rule_points_at_catalogue_badges(self):
        for rule_id, registered in REGISTRY.items():
            for badge_id in registered.badge_ids:
                self.assertIn(badge_id, badge_catalogue(), rule_id)

    def test_entries_have_every_field(self):
        raw = load_entries()
        self.assertEqual(len(raw), len(badge_catalogue()))
        for row in raw:
            self.assertEqual(set(row), set(catalogue.FIELDS), row["id"])
            self.assertIn(row["mode"], MODES)
            self.assertIn(row["audience"], AUDIENCES)
            self.assertEqual(row["staff_ok"], row["mode"] != "auto", row["id"])
            if row["mode"] != "auto":
                self.assertIsNone(row["rule"], row["id"])

    def test_old_import_path_is_the_same_loader(self):
        self.assertIs(reexported, badge_catalogue)


class CatalogueNormalisationTests(SimpleTestCase):
    def test_defaults_fill_missing_fields(self):
        result = normalise(entry())
        self.assertEqual(result["mode"], "reviewed")
        self.assertIsNone(result["rule"])
        self.assertEqual(result["tiers"], [])
        self.assertFalse(result["private"])
        self.assertFalse(result["reversible"])
        self.assertEqual(result["audience"], "everyone")
        self.assertIsNone(result["unit"])
        self.assertTrue(result["staff_ok"])

    def test_staff_ok_is_derived_from_mode(self):
        self.assertFalse(normalise(entry(mode="auto", rule="x.y"))["staff_ok"])
        for mode in ("approval", "confirm", "reviewed"):
            self.assertTrue(normalise(entry(mode=mode))["staff_ok"])
        self.assertTrue(normalise(entry(mode="auto", rule="x.y", staff_ok=True))["staff_ok"])

    def test_null_tiers_become_empty(self):
        self.assertEqual(normalise(entry(tiers=None))["tiers"], [])

    def test_defaults_are_not_shared_between_entries(self):
        first = normalise(entry())
        first["tiers"].append(5)
        self.assertEqual(normalise(entry())["tiers"], [])


class RuntimeLoaderTests(SimpleTestCase):
    def tearDown(self):
        badge_catalogue.cache_clear()

    def load(self, rows, rules=None):
        badge_catalogue.cache_clear()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "badge_catalogue.json"
            path.write_text(json.dumps(rows))
            with mock.patch.object(catalogue, "CATALOGUE_PATH", path), \
                    mock.patch.object(catalogue, "registry", return_value=rules or {}):
                with self.assertLogs(catalogue.logger, "WARNING") as logs:
                    catalogue.logger.warning("start")
                    result = badge_catalogue()
                    badge_catalogue()
                    inactive = catalogue.is_inactive("test.badge")
        return result, logs.output, inactive

    def test_unregistered_rule_is_inactive_and_logged_once(self):
        result, logs, inactive = self.load([entry(mode="auto", rule="founder.missing")])
        self.assertIn("test.badge", result)
        self.assertTrue(inactive)
        self.assertEqual(sum("test.badge" in line for line in logs), 1)

    def test_registered_rule_is_active(self):
        result, logs, inactive = self.load(
            [entry(mode="auto", rule="founder.here")], {"founder.here": rule("founder.here", "test.badge")},
        )
        self.assertFalse(inactive)
        self.assertEqual(sum("test.badge" in line for line in logs), 0)

    def test_unmapped_track_does_not_raise_at_runtime(self):
        result, _, _ = self.load([entry(track="Not a track")])
        self.assertEqual(result["test.badge"]["track"], "Not a track")

    def test_malformed_json_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "badge_catalogue.json"
            path.write_text("[{")
            with self.assertRaises(CatalogueError):
                load_entries(path)
            path.write_text(json.dumps({"id": "x.y"}))
            with self.assertRaises(CatalogueError):
                load_entries(path)
            path.write_text(json.dumps([{"name": "no id"}]))
            with self.assertRaises(CatalogueError):
                load_entries(path)


class StrictValidationTests(SimpleTestCase):
    tracks = {"Engineering": "data-engineering"}

    def errors(self, rows, rules=None):
        return validation_errors(rows, rules=rules or {}, tracks=self.tracks)

    def test_valid_rows_pass(self):
        rows = [entry(), entry(id="test.auto", mode="auto", rule="founder.ok", tiers=[1, 5],
                               unit=["thing", "things"])]
        self.assertEqual(self.errors(rows, {"founder.ok": rule("founder.ok", "test.auto")}), [])

    def test_duplicate_ids(self):
        self.assertIn("test.badge: duplicate id", self.errors([entry(), entry()]))

    def test_unknown_track(self):
        self.assertTrue(any("not mapped" in error for error in self.errors([entry(track="Nope")])))

    def test_bad_mode_and_audience(self):
        errors = self.errors([entry(mode="auto_plus", audience="staff")])
        self.assertTrue(any("mode" in error for error in errors))
        self.assertTrue(any("audience" in error for error in errors))

    def test_auto_rule_must_be_registered(self):
        self.assertTrue(any("not registered" in error for error in self.errors([entry(mode="auto", rule="x.y")])))
        self.assertTrue(any("not registered" in error for error in self.errors([entry(mode="auto")])))

    def test_other_modes_must_have_null_rule(self):
        for mode in ("approval", "confirm", "reviewed"):
            self.assertTrue(any("rule null" in error for error in self.errors([entry(mode=mode, rule="x.y")])))

    def test_tiers_must_be_strictly_ascending_from_one(self):
        for bad in ([5, 5], [10, 5], [0, 5], ["5"], [1.5], {"a": 1}):
            self.assertTrue(any("tiers" in error for error in self.errors([entry(tiers=bad)])), bad)
        self.assertEqual(self.errors([entry(tiers=None)]), [])

    def test_unit_shape_and_booleans(self):
        self.assertTrue(any("unit" in error for error in self.errors([entry(unit=["one"])])))
        self.assertTrue(any("private" in error for error in self.errors([entry(private="no")])))
        self.assertTrue(any("unknown fields" in error for error in self.errors([entry(colour="red")])))

    def test_registered_rule_badges_must_exist_and_use_it(self):
        errors = self.errors([entry()], {"founder.x": rule("founder.x", "missing.badge", "test.badge")})
        self.assertTrue(any("missing.badge is not in the catalogue" in error for error in errors))
        self.assertTrue(any("test.badge is not an auto badge" in error for error in errors))

    def test_backfill_only_rule_may_name_approval_badges(self):
        rows = [entry(mode="approval")]
        self.assertEqual(self.errors(rows, {"approval_history": rule("approval_history", "test.badge",
                                                                    backfill_only=True)}), [])

    def test_rule_registered_under_its_own_id(self):
        errors = self.errors([entry(mode="auto", rule="founder.a")], {"founder.a": rule("founder.b", "test.badge")})
        self.assertTrue(any("different id" in error for error in errors))


class CatalogueHelperTests(SimpleTestCase):
    def setUp(self):
        rows = {
            "test.tiered": normalise(entry(id="test.tiered", tiers=[1, 5, 10], unit=["event", "events"],
                                           private=True)),
            "test.plain": normalise(entry(id="test.plain")),
        }
        patcher = mock.patch.object(catalogue, "badge_catalogue", return_value=rows)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_helpers(self):
        self.assertEqual(catalogue.tiers("test.tiered"), [1, 5, 10])
        self.assertEqual(catalogue.tiers("nope.nope"), [])
        self.assertTrue(catalogue.is_private("test.tiered"))
        self.assertFalse(catalogue.is_private("test.plain"))
        self.assertEqual(catalogue.unit("test.tiered"), ["event", "events"])
        self.assertIsNone(catalogue.definition("nope.nope"))
        self.assertEqual(catalogue.next_tier("test.tiered", 5), 10)
        self.assertEqual(catalogue.next_tier("test.tiered", None), 1)
        self.assertIsNone(catalogue.next_tier("test.tiered", 10))
        self.assertEqual(catalogue.tier_level("test.tiered", 5), 2)
        self.assertIsNone(catalogue.tier_level("test.tiered", 4))
        self.assertTrue(catalogue.staff_ok("test.plain"))
