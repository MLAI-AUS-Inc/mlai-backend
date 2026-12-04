"""Database-free contracts for badge keys, the status machine and engine counts."""

from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.test import SimpleTestCase

from community_chat.volunteer import badge_counts
from community_chat.volunteer.badges import catalogue, keys
from community_chat.volunteer.badges.catalogue import normalise
from community_chat.volunteer.badges.eligibility import REASONS
from community_chat.volunteer.profile_progression import BADGE_KIND, BADGE_ORIGIN, BADGE_STATUS, PROFILE_KIND


class KeyBuilderTests(SimpleTestCase):
    def test_keys_match_the_documented_shapes(self):
        self.assertEqual(keys.grant_key(7, "hello.intro"), "volunteer-badge:7:hello.intro")
        self.assertEqual(keys.tier_key(7, "event.regular", 10), "volunteer-badge-tier:7:event.regular:10")
        self.assertEqual(keys.proposal_key(7, "event.lead", 2), "volunteer-badge-proposal:7:event.lead:2")
        self.assertEqual(keys.profile_key(7), "volunteer-profile:7")
        self.assertTrue(keys.tier_key(7, "event.regular", 10).startswith(keys.tier_prefix(7, "event.regular")))
        self.assertTrue(keys.proposal_key(7, "event.lead", 1).startswith(keys.proposal_prefix(7, "event.lead")))

    def test_keys_share_constants_with_the_existing_readers(self):
        self.assertEqual(keys.ORIGIN, BADGE_ORIGIN)
        self.assertEqual(keys.GRANT_KIND, BADGE_KIND)
        self.assertEqual(keys.AWARDED, BADGE_STATUS)
        self.assertEqual(keys.PROFILE_KIND, PROFILE_KIND)

    def test_keys_reject_bad_parts(self):
        for args in ((0, "a.b"), ("7", "a.b"), (7, "nodot"), (7, "a.b:c"), (7, "A.b"), (True, "a.b")):
            with self.assertRaises(ValueError, msg=args):
                keys.grant_key(*args)
        for threshold in (0, -1, "5", 1.0, None):
            with self.assertRaises(ValueError):
                keys.tier_key(7, "a.b", threshold)
        with self.assertRaises(ValueError):
            keys.proposal_key(7, "a.b", 0)

    def test_schema_fits(self):
        # status is CharField(20) and kind CharField(32), so the new values fit with no migration.
        for value in (keys.PROPOSED, keys.SKIPPED, keys.REVOKED, keys.AWARDED):
            self.assertLessEqual(len(value), 20)
        for value in (keys.GRANT_KIND, keys.TIER_KIND, keys.PROPOSAL_KIND):
            self.assertLessEqual(len(value), 32)
        self.assertLessEqual(len(keys.proposal_key(2**31, "a" * 40 + "." + "b" * 40, 999)), 255)


class StatusMachineTests(SimpleTestCase):
    def test_allowed_transitions(self):
        allowed = {
            (keys.GRANT_KIND, keys.AWARDED, keys.REVOKED), (keys.GRANT_KIND, keys.REVOKED, keys.AWARDED),
            (keys.TIER_KIND, keys.AWARDED, keys.REVOKED), (keys.TIER_KIND, keys.REVOKED, keys.AWARDED),
            (keys.PROPOSAL_KIND, keys.PROPOSED, keys.AWARDED), (keys.PROPOSAL_KIND, keys.PROPOSED, keys.SKIPPED),
        }
        statuses = (keys.AWARDED, keys.REVOKED, keys.PROPOSED, keys.SKIPPED, "pending")
        for kind in (keys.GRANT_KIND, keys.TIER_KIND, keys.PROPOSAL_KIND, "badge_earn_count"):
            for current in statuses:
                for new in statuses:
                    self.assertEqual(keys.can_transition(kind, current, new), (kind, current, new) in allowed,
                                     (kind, current, new))

    def test_initial_statuses(self):
        self.assertEqual(keys.INITIAL_STATUS[keys.GRANT_KIND], keys.AWARDED)
        self.assertEqual(keys.INITIAL_STATUS[keys.PROPOSAL_KIND], keys.PROPOSED)

    def test_identity_metadata_ignores_post_publication_keys(self):
        stored = dict(badge_id="a.b", public_reason="Reason text here", seen_at="x", member_visibility="hidden",
                      history=[], revoked_at="y", dated_by=1, dated_with_sha256="z", awarded_on="2026-01-01")
        self.assertEqual(keys.identity_metadata(stored), dict(badge_id="a.b", public_reason="Reason text here",
                                                             awarded_on="2026-01-01"))
        self.assertNotIn("awarded_on", keys.identity_metadata(stored, keep_awarded_on=False))
        self.assertEqual(keys.identity_metadata(None), {})

    def test_engine_rows(self):
        for source in ("auto", "approval", "backfill"):
            self.assertTrue(keys.is_engine_row({"source": source}))
        for metadata in ({}, {"source": "import"}, None, []):
            self.assertFalse(keys.is_engine_row(metadata))

    def test_reason_codes(self):
        self.assertEqual(REASONS, ("inactive", "deleting", "banned", "staff", "placeholder", "synthetic", "test_org"))


class EngineCountTests(SimpleTestCase):
    def setUp(self):
        rows = {
            "test.tiered": normalise(dict(id="test.tiered", name="T", track="Events", criterion="c", tiers=[1, 5, 10])),
            "test.plain": normalise(dict(id="test.plain", name="P", track="Events", criterion="c")),
        }
        patcher = mock.patch.object(catalogue, "badge_catalogue", return_value=rows)
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, **metadata):
        return SimpleNamespace(pk=uuid4(), actor_id=3, metadata=metadata)

    def test_untiered_engine_grant_counts_exactly_once(self):
        for source in ("auto", "approval", "backfill"):
            self.assertEqual(badge_counts.public_count(self.grant(source=source), "test.plain", None), dict(
                earn_count=1, earn_count_status="exact", earn_count_progress={}, next_tier=None,
            ))

    def test_tiered_engine_grant_counts_from_the_top_tier(self):
        grant = self.grant(source="auto")
        self.assertEqual(badge_counts.public_count(grant, "test.tiered", None, top_tier=5), dict(
            earn_count=5, earn_count_status="at_least", earn_count_progress={}, next_tier=10,
        ))
        self.assertEqual(badge_counts.public_count(grant, "test.tiered", None, top_tier=10)["next_tier"], None)
        self.assertEqual(badge_counts.public_count(grant, "test.tiered", None), dict(
            earn_count=1, earn_count_status="at_least", earn_count_progress={}, next_tier=1,
        ))

    def test_engine_grants_ignore_reviewed_count_receipts(self):
        receipt = SimpleNamespace(actor_id=3, metadata={"count": 99})
        self.assertEqual(badge_counts.public_count(self.grant(source="auto"), "test.plain", receipt)["earn_count"], 1)

    def test_import_grants_keep_the_reviewed_path(self):
        self.assertEqual(badge_counts.public_count(self.grant(), "test.plain", None), dict(
            earn_count=None, earn_count_status="unresolved", earn_count_progress={},
        ))
