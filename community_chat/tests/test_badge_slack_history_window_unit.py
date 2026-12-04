"""Incremental Slack history must preserve evidence outside a verified sweep."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from community_chat.volunteer.badges import slack_public_sync as sync
from community_chat.volunteer.badges.rules.base import MELBOURNE


class SlackHistoryWindowTests(SimpleTestCase):
    def setUp(self):
        self.start = datetime(2026, 11, 25, 16, tzinfo=MELBOURNE)
        self.now = datetime(2026, 12, 1, 18, tzinfo=MELBOURNE)
        self.room = SimpleNamespace(
            public_from=self.start, covered_through=self.now - timedelta(hours=12),
            room_id="CROOM", workspace="TMLAI", state={"member": True}, binding={},
            save=MagicMock(),
        )
        self.client = MagicMock()
        self.client.conversations_info.return_value = {"ok": True, "channel": {"is_member": True}}

    def test_incremental_scan_overlaps_last_frontier_and_fixes_its_bounds(self):
        with patch.object(sync.facts, "is_internal_room", return_value=True), patch.object(
            sync, "_locked", return_value=self.room
        ), patch.object(sync.transaction, "atomic"):
            sync._scan_room(self.client, self.room, self.now)

        older = self.room.covered_through - sync.HISTORY_OVERLAP
        self.assertEqual(self.room.state["oldest"], older.isoformat())
        self.assertEqual(self.room.state["window"], self.now.isoformat())

    def test_first_scan_starts_at_verified_public_opening(self):
        self.room.covered_through = None
        with patch.object(sync.facts, "is_internal_room", return_value=True), patch.object(
            sync, "_locked", return_value=self.room
        ), patch.object(sync.transaction, "atomic"):
            sync._scan_room(self.client, self.room, self.now)
        self.assertEqual(self.room.state["oldest"], self.start.isoformat())

    def test_cleanup_stays_within_sweep_and_next_scan_aligns_to_midnight(self):
        raw = MagicMock()
        oldest = self.now - timedelta(hours=48)
        with patch.object(sync.facts, "_raw", return_value=raw):
            sync._finish_scan(self.room, {"oldest": oldest.isoformat(), "seen": "test"}, self.now, self.now)
        self.assertEqual(raw.filter.call_args.kwargs["occurred_at__gte"], oldest)
        self.assertEqual(self.room.next_scan_at, self.now.replace(hour=0) + timedelta(days=1))
        self.assertEqual(self.room.covered_through, self.now)
