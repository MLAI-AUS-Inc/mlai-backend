"""Claim and cancellation regressions without a database or external adapters."""

import asyncio
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from integrations.services.community_bridge import worker


class PublicDeliveryWorkerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = worker.CommunityBridgeDiscordClient()
        self.addAsyncCleanup(self.client.close)
        self.enabled = self.enterContext(patch.object(worker, "message_sync_enabled", return_value=True))
        self.claim = self.enterContext(patch.object(worker, "claim_ready_deliveries"))
        self.send = self.enterContext(patch.object(self.client, "_process_claimed_public_delivery"))
        self.heartbeat = self.enterContext(patch.object(worker, "heartbeat"))

    async def test_initial_single_slow_send_still_polls_for_another_room(self):
        slow, other, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        polls = []

        def claim(free):
            polls.append((free, time.monotonic()))
            return {1: [{"id": 1}], 3: [{"id": 2}]}.get(len(polls), [])

        async def send(row):
            if row["id"] == 1:
                slow.set()
                await release.wait()
            else:
                other.set()

        self.claim.side_effect = claim
        self.send.side_effect = send
        task = asyncio.create_task(self.client._dispatch_public_deliveries(limit=2, poll_seconds=0.03))
        try:
            await asyncio.wait_for(slow.wait(), timeout=2)
            await asyncio.wait_for(other.wait(), timeout=2)
            self.assertFalse(task.done())
            self.assertEqual([free for free, _ in polls], [2, 1, 1])
            self.assertGreaterEqual(polls[-1][1] - polls[0][1], 0.05)
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=2)
        self.heartbeat.assert_called_once_with(worker.WORKER_ID, "public_delivery")

    async def test_full_batch_refills_one_free_slot_without_overclaiming_or_exceeding_limit(self):
        release, last = asyncio.Event(), asyncio.Event()
        ids = iter(range(100))
        active = set()
        started = []

        async def send(row):
            number = row["id"]
            active.add(number)
            started.append(number)
            if number < 3:
                await release.wait()
            if number == 5:
                last.set()
            active.remove(number)

        self.claim.side_effect = lambda free: [{"id": next(ids)} for _ in range(free)]
        self.send.side_effect = send
        task = asyncio.create_task(self.client.process_public_deliveries_once(limit=6))
        try:
            await asyncio.wait_for(last.wait(), timeout=2)
            self.assertEqual(active, {0, 1, 2})
            self.assertFalse(task.done())
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=2)
        self.assertEqual([call.args[0] for call in self.claim.call_args_list], [4, 1, 1])
        self.assertEqual(sorted(started), list(range(6)))

    async def test_continuous_worker_retains_slow_task_across_budget_and_joins_on_shutdown(self):
        started, stopped = set(), set()
        filled, block = asyncio.Event(), asyncio.Event()

        async def send(row):
            number = row["id"]
            started.add(number)
            try:
                if len(started) == 5:
                    filled.set()
                if number != 0:
                    await block.wait()
            finally:
                stopped.add(number)

        self.claim.side_effect = [[{"id": n} for n in range(4)], [{"id": 4}]]
        self.send.side_effect = send
        task = asyncio.create_task(self.client._dispatch_public_deliveries(
            limit=4, poll_seconds=0.03, continuous=True,
        ))
        try:
            await asyncio.wait_for(filled.wait(), timeout=2)
            self.assertEqual(stopped, {0})
            self.assertEqual([call.args[0] for call in self.claim.call_args_list], [4, 1])
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(stopped, set(range(5)))
        self.assertEqual(self.claim.call_count, 2)

    async def test_unexpected_failure_stops_claims_and_joins_siblings(self):
        started, stopped = asyncio.Event(), asyncio.Event()

        async def send(row):
            if row["id"] == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            else:
                await started.wait()
                raise RuntimeError("synthetic settlement failure")

        self.claim.return_value = [{"id": 1}, {"id": 2}]
        self.send.side_effect = send
        with self.assertRaisesRegex(RuntimeError, "synthetic settlement failure"):
            await asyncio.wait_for(self.client.process_public_deliveries_once(), timeout=2)
        self.assertTrue(stopped.is_set())
        self.claim.assert_called_once_with(4)

    async def test_empty_lane_makes_one_claim_per_poll(self):
        self.claim.return_value = []
        with patch.object(worker.asyncio, "sleep", side_effect=[None, asyncio.CancelledError]) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await self.client._dispatch_public_deliveries(limit=20, continuous=True, poll_seconds=2)
        self.assertEqual([call.args for call in self.claim.call_args_list], [(4,), (4,)])
        self.assertEqual([call.args for call in sleep.await_args_list], [(2,), (2,)])
        self.send.assert_not_awaited()

    async def test_legacy_mode_stays_serial_and_lease_loss_isolated(self):
        self.enabled.return_value = False
        self.claim.side_effect = [[{"id": 1}], [{"id": 2}], []]
        self.send.side_effect = [worker.LeaseLost("stale"), None]
        await self.client.process_public_deliveries_once()
        self.assertEqual([call.args for call in self.claim.call_args_list], [(1,), (1,), (1,)])
        self.assertEqual([call.args[0]["id"] for call in self.send.await_args_list], [1, 2])
        self.heartbeat.assert_not_called()

    async def test_discord_worker_uses_continuous_dispatch_only_for_durable_claims(self):
        with (
            patch.object(self.client, "_dispatch_public_deliveries", new_callable=AsyncMock) as dispatch,
            patch.object(self.client, "process_public_deliveries_once", new_callable=AsyncMock) as once,
        ):
            await self.client.delivery_loop.coro(self.client)
            dispatch.assert_awaited_once_with(limit=20, continuous=True)
            once.assert_not_awaited()
            self.enabled.return_value = False
            await self.client.delivery_loop.coro(self.client)
            once.assert_awaited_once_with(limit=20)
            dispatch.assert_awaited_once()

    async def test_headless_worker_passes_configured_poll_to_one_dispatcher(self):
        started, block = asyncio.Event(), asyncio.Event()

        async def dispatch(**kwargs):
            started.set()
            await block.wait()

        for name in ("_run_read_state_workers", "_run_history_workers", "_run_discovery_loop",
                     "_warm_workspace_directory_turn", "_member_channel_maintenance_turn"):
            self.enterContext(patch.object(worker, name, side_effect=block.wait))
        for name in ("process_private_deliveries_once", "process_sync_inbox_once"):
            self.enterContext(patch.object(self.client, name, side_effect=lambda **kwargs: None))
        with (
            patch.object(worker.settings, "COMMUNITY_BRIDGE_WORKER_POLL_SECONDS", 0.5),
            patch.object(worker, "reset_stale_processing_deliveries"),
            patch.object(self.client, "_dispatch_public_deliveries", side_effect=dispatch) as run,
        ):
            task = asyncio.create_task(worker._run_headless_delivery_worker(self.client))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                run.assert_awaited_once_with(limit=20, poll_seconds=0.5, continuous=True)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
