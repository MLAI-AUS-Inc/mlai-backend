import asyncio
import os
import socket
import time
import logging
import uuid
from typing import Optional
from threading import Lock
from urllib.parse import quote, urlencode

import discord
from discord.ext import tasks
from django.conf import settings
from slack_sdk.errors import SlackApiError

from integrations.models import CommunityBridgeDeliveryType, CommunityBridgePlatform
from integrations.services.community_bridge.buzz import BuzzBridgeClient
from integrations.services.community_bridge.ai_consent import send_with_ai_consent
from integrations.services.community_bridge.member_delivery import legacy_send
from integrations.services.community_bridge.coworking import is_coworking_request, deliver_coworking_request
from integrations.services.community_bridge.formatting import (
    build_mirrored_text,
    emoji_to_slack_reaction,
    normalize_discord_attachments,
    reaction_object_id,
    sanitize_discord_text,
)
from integrations.services.community_bridge.identity import (
    verified_identity_for_buzz,
    verified_identity_for_slack,
)
from integrations.services.community_bridge.slack import SlackBridgeClient
from integrations.services.community_bridge.store import (
    freeze_buzz_delivery,
    claim_ready_deliveries,
    complete_create_delivery,
    complete_delivery,
    defer_delivery,
    ingest_discord_event,
    mark_delivery_waiting_for_parent,
    mark_delivery_retry,
    mark_link_deleted,
    reset_stale_processing_deliveries,
    resolve_mapped_message,
    resolve_message_link,
)
from integrations.services.slack_dm_mirror import (
    HISTORY_REQUEST_INTERVAL_SECONDS,
    discover_grants_if_due,
    process_due_history_backfills,
    process_ready_deliveries as process_slack_dm_deliveries,
)

from integrations.services.message_sync.inbox import enabled as message_sync_enabled, process_inbox_once
from integrations.services.message_sync.scheduler import BudgetDeferred, LeaseLost, heartbeat
from integrations.services.message_sync.delivery import delivery_context, supersede_stale_mutation
from integrations.services.message_sync.runner import process_history_once
from integrations.services.message_sync.history import seed_states
from integrations.services.message_sync.discovery import discovery_poll_seconds
from integrations.services.message_sync.read_state import refresh_read_state_once
from integrations.services.message_sync.execution import run_lane, run_slots
from integrations.services.slack_workspace_users import warm_workspace_directory_once

logger = logging.getLogger(__name__)
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"[:100]
# Host/PID can repeat after a container process restart. Coverage cannot.
_discovery_heartbeat_at = 0.0
_discovery_completed = 0
_discovery_failed = 0
_discovery_error = ""
_discovery_heartbeat_lock = Lock()
_discovery_heartbeat_inflight = False


class ParentMappingPending(Exception):
    """A reply arrived before its parent had a destination message mapping."""

    def __init__(self, parent_message_id: str):
        self.parent_message_id = str(parent_message_id or "").strip()
        super().__init__(f"parent mapping is not ready: {self.parent_message_id}")


class UnsupportedDeliveryError(ValueError):
    """An immutable delivery payload that no retry can make supported."""

    permanent = True


class CommunityBridgeDiscordClient(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.messages = True
        intents.message_content = True
        super().__init__(intents=intents, max_messages=5000)
        self._sync_heartbeat_at = 0.0
        self._sync_completed_count = 0
        self._read_state_heartbeat_at = 0.0
        self._read_state_completed_count = 0
        self._history_seed_at = 0.0
        self._history_heartbeat_at = 0.0
        self._history_completed_count = 0
        self._delivery_heartbeat_at = {}
        self._delivery_loop_started = False
        self._slack_dm_maintenance_started = False
        self._slack_user_directory_started = False
        self._member_channel_maintenance_started = False

    async def setup_hook(self) -> None:
        await asyncio.to_thread(reset_stale_processing_deliveries)
        if not self._member_channel_maintenance_started:
            self.member_channel_maintenance_loop.start()
            self._member_channel_maintenance_started = True
        if not self._delivery_loop_started:
            self.delivery_loop.start()
            self._delivery_loop_started = True
        if not self._slack_dm_maintenance_started:
            self.slack_dm_discovery_loop.change_interval(seconds=discovery_poll_seconds())
            self.slack_dm_discovery_loop.start()
            if message_sync_enabled():
                self.slack_dm_history_loop.change_interval(seconds=1.0)
            self.slack_dm_history_loop.start()
            self.slack_dm_delivery_loop.start()
            if settings.MESSAGE_SYNC_DM_COMPOSE_ENABLED:
                self.dm_compose_loop.start()
            self.sync_inbox_loop.start()
            self.slack_read_state_loop.start()
            self._slack_dm_maintenance_started = True
        if not self._slack_user_directory_started:
            self.slack_user_directory_loop.start()
            self._slack_user_directory_started = True

    async def on_ready(self) -> None:
        logger.info("community_bridge_discord_ready user=%s", getattr(self.user, "id", ""))

    async def close(self) -> None:
        """Stop every maintenance lane before releasing the Discord connection."""
        for loop in (self.delivery_loop, self.slack_dm_delivery_loop,
                     self.slack_dm_discovery_loop, self.slack_dm_history_loop, self.sync_inbox_loop, self.slack_read_state_loop,
                     self.slack_user_directory_loop):
            loop.cancel()
        self.member_channel_maintenance_loop.cancel()
        self.dm_compose_loop.cancel()
        await super().close()

    async def on_message(self, message: discord.Message) -> None:
        if not self._should_process_message(message):
            return
        normalized = {
            "delivery_type": CommunityBridgeDeliveryType.CREATE,
            "source_channel_id": str(message.channel.id),
            "source_message_id": str(message.id),
            "source_parent_message_id": self._discord_parent_message_id(message),
            "source_author_id": str(message.author.id),
            "source_author_display_name": str(message.author.display_name or message.author.name or message.author.id),
            "text": sanitize_discord_text(message.content or ""),
            "attachments": normalize_discord_attachments(message.attachments),
        }
        raw_payload = {
            "message_id": str(message.id),
            "channel_id": str(message.channel.id),
            "guild_id": str(message.guild.id) if message.guild else "",
            "author_id": str(message.author.id),
            "edited_at": message.edited_at.isoformat() if message.edited_at else "",
        }
        await asyncio.to_thread(
            ingest_discord_event,
            receipt_key=f"message_create:{message.id}",
            source_channel_id=str(message.channel.id),
            event_type="message_create",
            normalized_event=normalized,
            raw_payload=raw_payload,
        )

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if not self._should_process_message(after):
            return
        if before.content == after.content and list(before.attachments) == list(after.attachments):
            return
        edit_marker = after.edited_at.isoformat() if after.edited_at else f"cache-{after.id}"
        normalized = {
            "delivery_type": CommunityBridgeDeliveryType.EDIT,
            "source_channel_id": str(after.channel.id),
            "source_message_id": str(after.id),
            "source_parent_message_id": self._discord_parent_message_id(after),
            "source_author_id": str(after.author.id),
            "source_author_display_name": str(after.author.display_name or after.author.name or after.author.id),
            "text": sanitize_discord_text(after.content or ""),
            "attachments": normalize_discord_attachments(after.attachments),
        }
        raw_payload = {
            "message_id": str(after.id),
            "channel_id": str(after.channel.id),
            "guild_id": str(after.guild.id) if after.guild else "",
            "author_id": str(after.author.id),
            "edited_at": edit_marker,
        }
        await asyncio.to_thread(
            ingest_discord_event,
            receipt_key=f"message_update:{after.id}:{edit_marker}",
            source_channel_id=str(after.channel.id),
            event_type="message_update",
            normalized_event=normalized,
            raw_payload=raw_payload,
        )

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.guild_id is None:
            return
        await asyncio.to_thread(
            ingest_discord_event,
            receipt_key=f"message_delete:{payload.message_id}",
            source_channel_id=str(payload.channel_id),
            event_type="message_delete",
            normalized_event={
                "delivery_type": CommunityBridgeDeliveryType.DELETE,
                "source_channel_id": str(payload.channel_id),
                "source_message_id": str(payload.message_id),
                "source_parent_message_id": "",
                "source_author_id": "",
                "source_author_display_name": "",
                "text": "",
                "attachments": [],
            },
            raw_payload={
                "message_id": str(payload.message_id),
                "channel_id": str(payload.channel_id),
                "guild_id": str(payload.guild_id),
            },
        )

    @tasks.loop(seconds=1.0)
    async def delivery_loop(self) -> None:
        if message_sync_enabled():
            await self._dispatch_public_deliveries(limit=20, continuous=True)
            return
        await self.process_public_deliveries_once(limit=20)

    @tasks.loop(seconds=0.75)
    async def dm_compose_loop(self):
        """Keep user-initiated provisioning separate from background history."""
        await _run_compose_workers()

    @tasks.loop(seconds=5.0)
    async def slack_dm_discovery_loop(self) -> None:
        from integrations.services.message_sync.event_routing import enabled as event_routing_enabled
        if event_routing_enabled():
            await _run_discovery_loop()
            return
        await asyncio.to_thread(_maintain_chat_accounts)

    @tasks.loop(seconds=5.0)
    async def member_channel_maintenance_loop(self) -> None:
        await _member_channel_maintenance_turn()

    @tasks.loop(seconds=3.0)
    async def slack_user_directory_loop(self) -> None:
        await _warm_workspace_directory_turn()

    @tasks.loop(seconds=HISTORY_REQUEST_INTERVAL_SECONDS)
    async def slack_dm_history_loop(self) -> None:
        # Stay within Slack's documented history baseline while Retry-After
        # responses can pause this independently from delivery retries.
        if message_sync_enabled():
            await _run_history_workers()
        else:
            await self.process_sync_history_once()

    async def process_sync_history_once(self) -> None:
        if not message_sync_enabled():
            await asyncio.to_thread(process_due_history_backfills, 1)
            return
        try:
            # Bounded lanes let one slow workspace release capacity to others;
            # durable conversation leases and method budgets govern admission.
            if time.monotonic() - self._history_seed_at >= 5:
                await asyncio.to_thread(seed_states)
                self._history_seed_at = time.monotonic()
            completed = await asyncio.gather(*(asyncio.to_thread(_history_turn, slot) for slot in range(4)))
            self._history_completed_count += sum(completed)
            if time.monotonic() - self._history_heartbeat_at >= 10:
                await asyncio.to_thread(heartbeat, WORKER_ID, "history", completed=self._history_completed_count)
                self._history_completed_count = 0
                self._history_heartbeat_at = time.monotonic()
        except Exception as exc:
            logger.warning("message_sync_history_tick_failed error_code=%s", type(exc).__name__)
            await asyncio.sleep(5)

    @tasks.loop(seconds=1.0)
    async def slack_dm_delivery_loop(self) -> None:
        await self.process_private_deliveries_once(limit=20)

    @tasks.loop(seconds=0.1)
    async def sync_inbox_loop(self) -> None:
        await self.process_sync_inbox_once()

    async def process_sync_inbox_once(self) -> None:
        if not message_sync_enabled():
            return
        try:
            self._sync_completed_count += await asyncio.to_thread(process_inbox_once)
            if time.monotonic() - self._sync_heartbeat_at >= 10:
                await asyncio.to_thread(heartbeat, WORKER_ID, "inbox", completed=self._sync_completed_count)
                self._sync_completed_count = 0
                self._sync_heartbeat_at = time.monotonic()
        except Exception as exc:
            logger.warning("message_sync_inbox_tick_failed error_code=%s", type(exc).__name__)
            await asyncio.sleep(5)

    @tasks.loop(seconds=1.0)
    async def slack_read_state_loop(self) -> None:
        if message_sync_enabled():
            await _run_read_state_workers()

    async def process_read_state_once(self) -> None:
        """Keep the shared unread cache warm independently of all client sessions."""
        if not message_sync_enabled():
            return
        try:
            self._read_state_completed_count += await asyncio.to_thread(refresh_read_state_once)
            if time.monotonic() - self._read_state_heartbeat_at >= 10:
                await asyncio.to_thread(heartbeat, WORKER_ID, "read_state", completed=self._read_state_completed_count)
                self._read_state_completed_count = 0
                self._read_state_heartbeat_at = time.monotonic()
        except Exception as exc:
            logger.warning("message_sync_read_state_tick_failed error_code=%s", type(exc).__name__)
            await asyncio.sleep(5)

    async def process_pending_deliveries_once(self, limit: int = 10) -> None:
        """Compatibility one-shot runner; production lanes run independently."""
        if not message_sync_enabled():
            # Preserve the legacy one-shot contract, including SQLite callers
            # that cannot run concurrent writes from different connections.
            await self.process_private_deliveries_once(limit)
            await self.process_public_deliveries_once(limit)
            return
        await asyncio.gather(
            self.process_private_deliveries_once(limit),
            self.process_public_deliveries_once(limit),
        )

    async def process_private_deliveries_once(self, limit: int = 10) -> None:
        private_batch_size = max(
            1,
            min(
                int(getattr(settings, "SLACK_DM_MIRROR_DELIVERY_BATCH_SIZE", 20)),
                20,
            ),
        )
        if not message_sync_enabled():
            await asyncio.to_thread(process_slack_dm_deliveries, limit, batch_size=private_batch_size)
            return
        # Independent owners can progress while one adapter call is slow. The
        # existing conversation/grant locks retain ordering and revocation.
        workers = min(4, max(1, limit))
        counts = [limit // workers + (1 if index < limit % workers else 0) for index in range(workers)]
        await asyncio.gather(*(asyncio.to_thread(
            process_slack_dm_deliveries, count, batch_size=private_batch_size,
        ) for count in counts))
        await self._record_delivery_health("private_delivery")

    async def _record_delivery_health(self, lane):
        if message_sync_enabled() and time.monotonic() - self._delivery_heartbeat_at.get(lane, 0) >= 10:
            await asyncio.to_thread(heartbeat, WORKER_ID, lane)
            self._delivery_heartbeat_at[lane] = time.monotonic()

    async def process_public_deliveries_once(self, limit: int = 10) -> None:
        """Drain a bounded number of claims and await all admitted sends."""
        await self._dispatch_public_deliveries(limit=limit)

    async def _dispatch_public_deliveries(self, *, limit: int, poll_seconds=1.0, continuous=False):
        """Refill free slots with a single claimant, keeping the legacy path serial."""
        async def deliver(delivery):
            try:
                await self._process_claimed_public_delivery(delivery)
            except LeaseLost:
                logger.info("message_sync_stale_delivery_discarded delivery_id=%s", delivery["id"])

        slots = 4 if message_sync_enabled() else 1
        budget = remaining = max(1, limit)
        active = set()
        try:
            while True:
                # Claim only for immediately available slots. A single batch
                # runs lease recovery once even when all four slots are idle.
                free = min(slots - len(active), remaining)
                if free:
                    deliveries = await asyncio.to_thread(claim_ready_deliveries, free)
                    remaining -= len(deliveries)
                    active.update(asyncio.create_task(deliver(row)) for row in deliveries)
                    if not deliveries:
                        await self._record_delivery_health("public_delivery")

                if continuous and (not remaining or not active):
                    # A new budget window must not wait for the previous
                    # window's slowest delivery. It still occupies its slot.
                    await asyncio.sleep(poll_seconds)
                    remaining = budget
                    done = {task for task in active if task.done()}
                elif not active:
                    return
                else:
                    # Even a single in-flight row could take a long time.
                    # Poll for new rooms while capacity is available.
                    timeout = poll_seconds if remaining and len(active) < slots else None
                    done, _ = await asyncio.wait(active, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)

                for task in done:
                    task.result()
                active.difference_update(done)
                if done:
                    await self._record_delivery_health("public_delivery")
        finally:
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)

    async def _process_claimed_public_delivery(self, delivery: dict) -> None:
        with delivery_context(delivery):
            try:
                if message_sync_enabled() and await asyncio.to_thread(supersede_stale_mutation, delivery["id"]):
                    return
                await self._process_delivery(delivery)
            except BudgetDeferred as exc:
                await asyncio.to_thread(defer_delivery, delivery_id=delivery["id"], retry_after=exc.retry_after,
                                        reason=getattr(exc, "reason", "provider_budget_deferred"))
            except ParentMappingPending as exc:
                await asyncio.to_thread(
                    mark_delivery_waiting_for_parent,
                    delivery_id=delivery["id"],
                    parent_message_id=exc.parent_message_id,
                )
            except Exception as exc:
                from .public_echo import PublicReactionSuperseded

                if isinstance(exc, PublicReactionSuperseded):
                    await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
                    return
                logger.exception(
                    "community_bridge_delivery_failed delivery_id=%s target_platform=%s adapter_error=%s",
                    delivery["id"],
                    delivery["target_platform"],
                    getattr(exc, "adapter_error", "") or "-",
                )
                await asyncio.to_thread(
                    mark_delivery_retry,
                    delivery_id=delivery["id"],
                    error_text=f"{exc.__class__.__name__}: {exc}",
                    permanent=bool(getattr(exc, "permanent", False)),
                )

    async def _process_delivery(self, delivery: dict) -> None:
        from roo.boost_verification import mirror_create_decision

        from .member_delivery import required, execute

        boost = await asyncio.to_thread(mirror_create_decision, delivery)
        if boost == "cancel":
            await asyncio.to_thread(
                mark_delivery_retry, delivery_id=delivery["id"],
                error_text="boost_rejected_before_mirror", permanent=True,
            )
            return
        if boost == "wait":
            raise BudgetDeferred(15, reason="boost_verification_pending")
        if delivery.get("target_platform") in {CommunityBridgePlatform.SLACK, CommunityBridgePlatform.BUZZ} and await asyncio.to_thread(required, delivery):
            await asyncio.to_thread(execute, delivery)
            return
        if delivery.get("target_platform") == CommunityBridgePlatform.SLACK:
            from .community_delivery import required as community_required, execute as community_execute

            if await asyncio.to_thread(community_required, delivery):
                await asyncio.to_thread(community_execute, delivery)
                return
        if delivery["target_platform"] == CommunityBridgePlatform.DISCORD:
            await self._deliver_to_discord(delivery)
            return
        if delivery["target_platform"] == CommunityBridgePlatform.SLACK:
            await self._deliver_to_slack(delivery)
            return
        if delivery["target_platform"] == CommunityBridgePlatform.BUZZ:
            await self._deliver_to_buzz(delivery)
            return
        raise UnsupportedDeliveryError(f"No community bridge adapter for {delivery['target_platform']}")

    async def _deliver_to_discord(self, delivery: dict) -> None:
        target_channel = await self._get_channel_or_fetch(delivery["target_channel_id"])
        if target_channel is None:
            raise RuntimeError(f"Discord channel not found: {delivery['target_channel_id']}")

        payload = dict(delivery["payload"] or {})
        author_display_name = await self._resolve_author_display_name(
            payload,
            source_platform=delivery["source_platform"], delivery=delivery,
            channel=delivery.get("channel"),
        )
        body = await self._resolve_message_body(
            payload,
            source_platform=delivery["source_platform"], delivery=delivery,
        )
        content = build_mirrored_text(
            destination_platform=CommunityBridgePlatform.DISCORD,
            source_platform=delivery["source_platform"],
            author_display_name=author_display_name,
            body=body,
            attachments=payload.get("attachments") or [],
        )

        if delivery["delivery_type"] == CommunityBridgeDeliveryType.CREATE:
            parent_message_id = await self._resolve_parent_destination_message(delivery)
            message_reference = None
            if parent_message_id:
                message_reference = discord.MessageReference(
                    message_id=int(parent_message_id),
                    channel_id=int(delivery["target_channel_id"]),
                    fail_if_not_exists=False,
                )
            message = await target_channel.send(
                content=content,
                reference=message_reference,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await asyncio.to_thread(
                complete_create_delivery,
                delivery_id=delivery["id"],
                destination_message_id=str(message.id),
                destination_channel_id=str(message.channel.id),
                destination_parent_message_id=parent_message_id,
                destination_payload={"channel_id": str(message.channel.id), "message_id": str(message.id)},
            )
            return

        link = await asyncio.to_thread(
            resolve_message_link,
            source_platform=delivery["source_platform"],
            source_channel_id=delivery["source_channel_id"],
            source_message_id=delivery["source_message_id"],
            destination_platform=CommunityBridgePlatform.DISCORD,
        )
        if not link:
            await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
            return

        message = target_channel.get_partial_message(int(link["destination_message_id"]))
        if delivery["delivery_type"] == CommunityBridgeDeliveryType.EDIT:
            try:
                await message.edit(content=content, allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
                return
            await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
            return

        if delivery["delivery_type"] == CommunityBridgeDeliveryType.DELETE:
            try:
                await message.delete()
            except discord.NotFound:
                pass
            await asyncio.to_thread(
                mark_link_deleted,
                source_platform=delivery["source_platform"],
                source_channel_id=delivery["source_channel_id"],
                source_message_id=delivery["source_message_id"],
                destination_platform=CommunityBridgePlatform.DISCORD,
            )
            await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
            return

    async def _deliver_to_slack(self, delivery: dict) -> None:
        payload = dict(delivery["payload"] or {})
        if delivery["delivery_type"] in {
            CommunityBridgeDeliveryType.REACTION_ADD,
            CommunityBridgeDeliveryType.REACTION_REMOVE,
        }:
            await self._deliver_reaction_to_slack(delivery, payload)
            return
        author_display_name = await self._resolve_author_display_name(
            payload,
            source_platform=delivery["source_platform"], delivery=delivery,
            channel=delivery.get("channel"),
        )
        from integrations.services.slack_channel_mentions import render_slack_mentions
        from .member_metadata import prepare_legacy_text
        body, mention_ids = render_slack_mentions(
            str(payload.get("text") or ""), (payload.get("metadata") or {}).get("slack_mention_tags") or [],
        )
        body = await asyncio.to_thread(prepare_legacy_text, delivery, body, mention_ids)
        text = build_mirrored_text(
            destination_platform=CommunityBridgePlatform.SLACK,
            source_platform=delivery["source_platform"],
            author_display_name=author_display_name,
            body=body,
            attachments=payload.get("attachments") or [],
            source_url=(
                f"{settings.COMMUNITY_CHAT_FRONTEND_URL.rstrip('/')}/channels/"
                f"{quote(delivery['source_channel_id'], safe='')}?"
                f"{urlencode({'messageId': delivery['source_message_id']})}"
                if delivery["source_platform"] == CommunityBridgePlatform.BUZZ
                else ""
            ),
        )

        if delivery["delivery_type"] == CommunityBridgeDeliveryType.CREATE:
            thread_ts = await self._resolve_parent_destination_message(delivery)
            if is_coworking_request(delivery):
                await deliver_coworking_request(delivery, text, thread_ts)
                return
            response = await asyncio.to_thread(
                legacy_send,
                delivery,
                SlackBridgeClient.post_message,
                require_ai=True,
                channel_id=delivery["target_channel_id"],
                text=text,
                thread_ts=thread_ts,
                client_msg_id=str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"mlai-community-bridge:{delivery['id']}",
                    )
                ),
            )
            await asyncio.to_thread(
                complete_create_delivery,
                delivery_id=delivery["id"],
                destination_message_id=str(response.get("message_id") or ""),
                destination_channel_id=str(response.get("channel") or delivery["target_channel_id"]),
                destination_parent_message_id=thread_ts,
                destination_payload=response,
            )
            return

        link = await asyncio.to_thread(
            resolve_message_link,
            source_platform=delivery["source_platform"],
            source_channel_id=delivery["source_channel_id"],
            source_message_id=delivery["source_message_id"],
            destination_platform=CommunityBridgePlatform.SLACK,
        )
        if not link:
            await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
            return

        if delivery["delivery_type"] == CommunityBridgeDeliveryType.EDIT:
            try:
                await asyncio.to_thread(
                    legacy_send,
                    delivery,
                    SlackBridgeClient.update_message,
                    require_ai=True,
                    channel_id=link["destination_channel_id"],
                    message_id=link["destination_message_id"],
                    text=text,
                )
            except SlackApiError as exc:
                if exc.response.get("error") == "message_not_found":
                    await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
                    return
                raise
            await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
            return

        if delivery["delivery_type"] == CommunityBridgeDeliveryType.DELETE:
            try:
                await asyncio.to_thread(
                    legacy_send, delivery, SlackBridgeClient.delete_message,
                    channel_id=link["destination_channel_id"],
                    message_id=link["destination_message_id"],
                )
            except SlackApiError as exc:
                if exc.response.get("error") != "message_not_found":
                    raise
            await asyncio.to_thread(
                mark_link_deleted,
                source_platform=delivery["source_platform"],
                source_channel_id=delivery["source_channel_id"],
                source_message_id=delivery["source_message_id"],
                destination_platform=CommunityBridgePlatform.SLACK,
            )
            await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
            return

    async def _deliver_reaction_to_slack(self, delivery: dict, payload: dict) -> None:
        operation = delivery["delivery_type"]
        reaction = emoji_to_slack_reaction(str(payload.get("text") or ""))
        if not reaction:
            raise UnsupportedDeliveryError("reaction is not in the approved Slack bridge set")

        if operation == CommunityBridgeDeliveryType.REACTION_ADD:
            target_message_id = await self._resolve_parent_destination_message(delivery)
            if not target_message_id:
                await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
                return
            try:
                await asyncio.to_thread(
                    legacy_send,
                    delivery,
                    SlackBridgeClient.add_reaction,
                    require_ai=True,
                    channel_id=delivery["target_channel_id"],
                    message_id=target_message_id,
                    reaction=reaction,
                )
            except SlackApiError as exc:
                if exc.response.get("error") != "already_reacted":
                    raise
            destination_id = reaction_object_id(
                message_id=target_message_id,
                reaction=reaction,
                author_id=delivery["source_message_id"],
            )
            await asyncio.to_thread(
                complete_create_delivery,
                delivery_id=delivery["id"],
                destination_message_id=destination_id,
                destination_channel_id=delivery["target_channel_id"],
                destination_parent_message_id=target_message_id,
                destination_payload={
                    "channel_id": delivery["target_channel_id"],
                    "message_id": target_message_id,
                    "reaction": reaction,
                },
            )
            return

        link = await asyncio.to_thread(
            resolve_message_link,
            source_platform=delivery["source_platform"],
            source_channel_id=delivery["source_channel_id"],
            source_message_id=delivery["source_message_id"],
            destination_platform=CommunityBridgePlatform.SLACK,
        )
        if not link:
            await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
            return
        destination = dict(link.get("destination_payload") or {})
        try:
            await asyncio.to_thread(
                legacy_send, delivery, SlackBridgeClient.remove_reaction,
                channel_id=str(destination.get("channel_id") or link["destination_channel_id"]),
                message_id=str(destination.get("message_id") or ""),
                reaction=str(destination.get("reaction") or reaction),
            )
        except SlackApiError as exc:
            if exc.response.get("error") not in {"no_reaction", "message_not_found"}:
                raise
        await asyncio.to_thread(
            mark_link_deleted,
            source_platform=delivery["source_platform"],
            source_channel_id=delivery["source_channel_id"],
            source_message_id=delivery["source_message_id"],
            destination_platform=CommunityBridgePlatform.SLACK,
        )
        await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])

    async def _deliver_to_buzz(self, delivery: dict) -> None:
        payload = dict(delivery["payload"] or {})
        frozen = delivery.get("canonical_envelope") or payload.get("_buzz_envelope_v1")
        if frozen is not None:
            if not isinstance(frozen, dict) or not frozen:
                raise UnsupportedDeliveryError("Invalid durable Buzz envelope")
            await self._send_frozen_buzz_delivery(delivery, frozen)
            return
        operation = delivery["delivery_type"]
        channel = dict(delivery.get("channel") or {})
        slack_workspace_id = str(channel.get("slack_workspace_id") or "").strip()
        source_author_id = str(payload.get("source_author_id") or "").strip()
        payload_metadata = dict(payload.get("metadata") or {})
        provenance_message_id = str(
            payload_metadata.get("slack_message_id")
            or delivery["source_message_id"]
        ).strip()
        identity = await asyncio.to_thread(
            verified_identity_for_slack,
            slack_workspace_id=slack_workspace_id,
            slack_user_id=source_author_id,
        )
        author_display_name = str(payload.get("source_author_display_name") or "").strip()
        author_avatar_url = str(payload.get("source_author_avatar_url") or "").strip()
        if (
            delivery["source_platform"] == CommunityBridgePlatform.SLACK
            and source_author_id
            and operation
            in {
                CommunityBridgeDeliveryType.CREATE,
                CommunityBridgeDeliveryType.EDIT,
            }
            and (not author_display_name or not author_avatar_url)
        ):
            slack_profile = await asyncio.to_thread(
                SlackBridgeClient.get_user_profile, source_author_id, workspace_id=slack_workspace_id,
            )
            author_display_name = author_display_name or str(
                slack_profile.get("display_name") or ""
            ).strip()
            author_avatar_url = author_avatar_url or str(
                slack_profile.get("avatar_url") or ""
            ).strip()
        provenance = {
            "source_workspace_id": slack_workspace_id,
            "source_channel_id": delivery["source_channel_id"],
            "source_message_id": provenance_message_id,
            "source_author_id": source_author_id,
            "source_author_display_name": author_display_name,
            "source_author_avatar_url": author_avatar_url,
            "linked_pubkey": str((identity or {}).get("buzz_pubkey") or ""),
            "linked_profile_id": str(
                (identity or {}).get("user_profile_id") or ""
            ),
            "source_created_at": int(payload_metadata.get("slack_created_at") or 0),
        }
        if delivery['source_platform'] == CommunityBridgePlatform.SLACK and operation == CommunityBridgeDeliveryType.CREATE:
            from integrations.services.slack_mentions import delivery_mention_pubkeys
            mentions = await asyncio.to_thread(delivery_mention_pubkeys, slack_workspace_id,
                payload_metadata.get('slack_raw_text') or payload.get('text') or '')
            if mentions:
                provenance['mention_pubkeys'] = mentions
        text = ""
        if operation not in {
            CommunityBridgeDeliveryType.DELETE,
            CommunityBridgeDeliveryType.REACTION_ADD,
            CommunityBridgeDeliveryType.REACTION_REMOVE,
        }:
            if not author_display_name:
                author_display_name = await self._resolve_author_display_name(
                    payload,
                    source_platform=delivery["source_platform"], delivery=delivery,
                    channel=channel,
                )
            body = await self._resolve_message_body(
                payload,
                source_platform=delivery["source_platform"], delivery=delivery,
            )
            text = build_mirrored_text(
                destination_platform=CommunityBridgePlatform.BUZZ,
                source_platform=delivery["source_platform"],
                author_display_name=author_display_name,
                body=body,
                attachments=payload.get("attachments") or [],
            )

        if operation in {
            CommunityBridgeDeliveryType.CREATE,
            CommunityBridgeDeliveryType.REACTION_ADD,
        }:
            parent_message_id = await self._resolve_parent_destination_message(delivery)
            if operation == CommunityBridgeDeliveryType.REACTION_ADD:
                if not parent_message_id:
                    await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])
                    return
                text = str(payload.get("text") or "").strip()
            await self._freeze_and_send_buzz_delivery(
                delivery,
                delivery_id=str(delivery["id"]),
                # Preserve this timestamp across every retry. The relay admits
                # delayed deliveries only for its configured public bridge;
                # Slack chronology remains in bridge-source-created-at.
                created_at=int(delivery["created_at"]),
                operation=operation,
                channel_id=delivery["target_channel_id"],
                text=text,
                parent_message_id=parent_message_id,
                target_message_id=(
                    parent_message_id
                    if operation == CommunityBridgeDeliveryType.REACTION_ADD
                    else ""
                ),
                broadcast=bool(payload_metadata.get("broadcast"))
                if operation == CommunityBridgeDeliveryType.CREATE
                else False,
                **provenance,
            )
            return

        override_target_message_id = str(
            payload_metadata.get("destination_message_id_override") or ""
        ).strip().lower()
        if override_target_message_id:
            if operation != CommunityBridgeDeliveryType.DELETE or not _is_buzz_event_id(
                override_target_message_id
            ):
                raise UnsupportedDeliveryError("Invalid reconciliation destination override")
            await self._freeze_and_send_buzz_delivery(
                delivery,
                delivery_id=str(delivery["id"]),
                created_at=int(delivery["created_at"]),
                operation=operation,
                channel_id=delivery["target_channel_id"],
                text="",
                target_message_id=override_target_message_id,
                **provenance,
            )
            return

        link = await asyncio.to_thread(
            resolve_message_link,
            source_platform=delivery["source_platform"],
            source_channel_id=delivery["source_channel_id"],
            source_message_id=delivery["source_message_id"],
            destination_platform=CommunityBridgePlatform.BUZZ,
        )
        if not link:
            # An edit/delete can overtake a delayed create. Park it on the
            # same durable dependency machinery used by thread replies.
            raise ParentMappingPending(delivery["source_message_id"])

        if operation == CommunityBridgeDeliveryType.DELETE and not source_author_id:
            # Slack can omit previous_message. The bridge already knows the
            # author of this exact copy from its create acknowledgement.
            source_author_id = link["source_author_id"]
            if link["destination_channel_id"] != delivery["target_channel_id"]:
                raise UnsupportedDeliveryError("Slack deletion target mapping changed")
            if not source_author_id:
                raise UnsupportedDeliveryError("Missing author on the Slack message link")
            provenance["source_author_id"] = source_author_id

        await self._freeze_and_send_buzz_delivery(
            delivery,
            delivery_id=str(delivery["id"]),
            created_at=int(delivery["created_at"]),
            operation=operation,
            channel_id=link["destination_channel_id"],
            text=text,
            target_message_id=link["destination_message_id"],
            **provenance,
        )

    async def _freeze_and_send_buzz_delivery(self, delivery: dict, **envelope) -> None:
        from integrations.services.slack_custom_emoji import load_catalog, catalog_names, needs_catalog, present
        if delivery.get("source_platform") == "slack" and not delivery.get("canonical_envelope"):
            catalog = await asyncio.to_thread(load_catalog, envelope.get("source_workspace_id", ""), requested_names=catalog_names(envelope.get("text"))) if needs_catalog(envelope.get("text")) else {}
            envelope["text"], emojis = present(envelope.get("text", ""), catalog)
            if emojis:
                envelope["emojis"] = emojis
        frozen = await asyncio.to_thread(
            freeze_buzz_delivery, delivery_id=delivery["id"], envelope=envelope,
        )
        await self._send_frozen_buzz_delivery(delivery, frozen)

    async def _send_frozen_buzz_delivery(self, delivery: dict, envelope: dict) -> None:
        response = await asyncio.to_thread(legacy_send, delivery, BuzzBridgeClient.deliver, **envelope)
        operation = delivery["delivery_type"]
        if operation in {
            CommunityBridgeDeliveryType.CREATE,
            CommunityBridgeDeliveryType.REACTION_ADD,
        }:
            await asyncio.to_thread(
                complete_create_delivery,
                delivery_id=delivery["id"],
                destination_message_id=response["message_id"],
                destination_channel_id=response["channel_id"],
                destination_parent_message_id=envelope.get("parent_message_id", ""),
                destination_payload=response,
            )
            return
        metadata = (delivery.get("payload") or {}).get("metadata") or {}
        if operation in {
            CommunityBridgeDeliveryType.DELETE,
            CommunityBridgeDeliveryType.REACTION_REMOVE,
        } and not metadata.get("destination_message_id_override"):
            await asyncio.to_thread(
                mark_link_deleted,
                source_platform=delivery["source_platform"],
                source_channel_id=delivery["source_channel_id"],
                source_message_id=delivery["source_message_id"],
                destination_platform=CommunityBridgePlatform.BUZZ,
            )
        await asyncio.to_thread(complete_delivery, delivery_id=delivery["id"])

    async def _resolve_parent_destination_message(self, delivery: dict) -> str:
        source_parent_message_id = str(delivery.get("source_parent_message_id") or "").strip()
        if not source_parent_message_id:
            return ""
        link = await asyncio.to_thread(
            resolve_mapped_message,
            source_platform=delivery["source_platform"],
            source_channel_id=delivery["source_channel_id"],
            source_message_id=source_parent_message_id,
            destination_platform=delivery["target_platform"],
        )
        if not link:
            raise ParentMappingPending(source_parent_message_id)
        destination_message_id = str(link.get("destination_message_id") or "").strip()
        if not destination_message_id:
            raise ParentMappingPending(source_parent_message_id)
        return destination_message_id

    async def _get_channel_or_fetch(self, channel_id: str) -> Optional[discord.abc.Messageable]:
        normalized_channel_id = str(channel_id or "").strip()
        if not normalized_channel_id:
            return None
        channel = self.get_channel(int(normalized_channel_id))
        if channel is not None:
            return channel
        try:
            return await self.fetch_channel(int(normalized_channel_id))
        except Exception:
            return None

    async def _resolve_author_display_name(
        self,
        payload: dict,
        *,
        source_platform: str,
        channel: Optional[dict] = None,
        delivery: Optional[dict] = None,
    ) -> str:
        display_name = str(payload.get("source_author_display_name") or "").strip()
        if display_name:
            return display_name
        user_id = str(payload.get("source_author_id") or "").strip()
        if source_platform == CommunityBridgePlatform.BUZZ and user_id:
            identity = await asyncio.to_thread(
                verified_identity_for_buzz,
                slack_workspace_id=str((channel or {}).get("slack_workspace_id") or ""),
                buzz_pubkey=user_id,
            )
            if identity:
                return str(identity.get("display_name") or user_id)
        if source_platform == CommunityBridgePlatform.SLACK and user_id:
            return await asyncio.to_thread(
                SlackBridgeClient.get_user_display_name, user_id,
                workspace_id=str((channel or {}).get("slack_workspace_id") or ""),
            )
        return user_id or "Unknown user"

    async def _resolve_message_body(self, payload: dict, *, source_platform: str, delivery: Optional[dict] = None) -> str:
        body = str(payload.get("text") or "")
        if source_platform != CommunityBridgePlatform.SLACK:
            return body
        metadata = dict(payload.get("metadata") or {})
        display_markdown = metadata.get("slack_display_markdown")
        if isinstance(display_markdown, str):
            return await asyncio.to_thread(
                SlackBridgeClient.resolve_markdown_entities, display_markdown,
                workspace_id=str(((delivery or {}).get("channel") or {}).get("slack_workspace_id") or ""),
            )
        raw_text = str(metadata.get("slack_raw_text") or "")
        if not raw_text:
            return body
        return await asyncio.to_thread(SlackBridgeClient.resolve_message_text, raw_text,
            workspace_id=str(((delivery or {}).get("channel") or {}).get("slack_workspace_id") or ""))

    def _should_process_message(self, message: discord.Message) -> bool:
        if message.guild is None:
            return False
        if isinstance(message.channel, discord.Thread):
            return False
        if message.author.bot:
            return False
        if message.type not in {discord.MessageType.default, discord.MessageType.reply}:
            return False
        return True

    def _discord_parent_message_id(self, message: discord.Message) -> str:
        if message.reference and message.reference.message_id:
            return str(message.reference.message_id)
        return ""


def run_bridge_worker() -> None:
    if not str(getattr(settings, "SLACK_BRIDGE_BOT_TOKEN", "") or "").strip():
        raise RuntimeError("SLACK_BRIDGE_BOT_TOKEN is required")
    token = str(getattr(settings, "DISCORD_BRIDGE_BOT_TOKEN", "") or "").strip()
    client = CommunityBridgeDiscordClient()
    if token:
        client.run(token, log_handler=None)
        return
    if not BuzzBridgeClient.is_configured():
        raise RuntimeError("configure either Discord or the MLAI Chat bridge adapter")
    asyncio.run(_run_headless_delivery_worker(client))


def _is_buzz_event_id(value: str) -> bool:
    return len(value) == 64 and all(
        character.isdigit() or character in "abcdef" for character in value
    )


async def _run_headless_delivery_worker(client: CommunityBridgeDiscordClient) -> None:
    await asyncio.to_thread(reset_stale_processing_deliveries)
    poll_seconds = max(
        0.25,
        min(float(getattr(settings, "COMMUNITY_BRIDGE_WORKER_POLL_SECONDS", 1.0)), 60.0),
    )
    logger.info("community_bridge_headless_worker_ready target=mlai_chat")
    async def history_loop():
        if message_sync_enabled():
            await _run_history_workers()
            return
        while True:
            await client.process_sync_history_once()
            await asyncio.sleep(1.0 if message_sync_enabled() else HISTORY_REQUEST_INTERVAL_SECONDS)

    async def delivery_loop():
        if message_sync_enabled():
            await client._dispatch_public_deliveries(limit=20, poll_seconds=poll_seconds, continuous=True)
            return
        while True:
            await client.process_public_deliveries_once(limit=20)
            await asyncio.sleep(poll_seconds)

    async def private_delivery_loop():
        while True:
            await client.process_private_deliveries_once(limit=20)
            await asyncio.sleep(poll_seconds)

    async def inbox_loop():
        while True:
            await client.process_sync_inbox_once()
            await asyncio.sleep(0.1)

    async def read_state_loop():
        if message_sync_enabled():
            await _run_read_state_workers()
            return
        while True:
            await client.process_read_state_once()
            await asyncio.sleep(1.0)

    async def user_directory_loop():
        while True:
            await _warm_workspace_directory_turn()
            await asyncio.sleep(3.0)

    async def member_channel_loop():
        while True:
            await _member_channel_maintenance_turn()
            await asyncio.sleep(5.0)

    async with asyncio.TaskGroup() as group:
        if settings.MESSAGE_SYNC_DM_COMPOSE_ENABLED:
            group.create_task(_run_compose_workers())
        group.create_task(inbox_loop())
        group.create_task(read_state_loop())
        group.create_task(_run_discovery_loop())
        group.create_task(history_loop())
        group.create_task(delivery_loop())
        group.create_task(private_delivery_loop())
        group.create_task(user_directory_loop())
        group.create_task(member_channel_loop())


async def _run_compose_workers():
    from integrations.services.slack_dm_operations import process_compose

    # Independent slots keep a single slow Slack account from blocking others.
    await run_slots(lambda _: process_compose(), slots=2, idle_seconds=0.75)


def _history_turn(slot):
    """One slot checks for blocked live callbacks first, then joins ordinary repair."""
    return process_history_once(seed=False, prefer_import=slot % 2 == 0, prefer_live=slot == 1)


async def _run_history_workers():
    """Share four slots across live verification, imports and ordinary repair."""
    await run_lane(
        _history_turn,
        worker_id=WORKER_ID, lane="history", slots=4, seed=seed_states,
    )


async def _run_read_state_workers():
    """Keep read receipts and unread sweeps independent of history executor load."""
    await run_lane(lambda _: refresh_read_state_once(), worker_id=WORKER_ID, lane="read_state", slots=2)


async def _run_discovery_loop() -> None:
    """Poll once per configured turn even with no work; never spin on deferral."""
    from integrations.services.message_sync.event_routing import enabled as event_routing_enabled
    if event_routing_enabled():
        # One slow owner's directory/provider work cannot occupy every event
        # slot. Both slots still acquire the same durable owner lease, respect
        # the global poll cap and run authority reduction before each claim.
        await run_slots(lambda _: _maintain_chat_accounts(), slots=2, idle_seconds=1.0)
        return
    while True:
        await asyncio.to_thread(_maintain_chat_accounts)
        await asyncio.sleep(discovery_poll_seconds())


async def _warm_workspace_directory_turn() -> None:
    try:
        await asyncio.to_thread(warm_workspace_directory_once)
    except Exception as exc:
        logger.warning("slack_user_directory_warm_failed error_code=%s", type(exc).__name__)


async def _member_channel_maintenance_turn() -> None:
    """Keep existing-room reductions alive before gated source expansion."""
    from .member_channels import process_refreshes_once, process_room_reductions_once, sync_audiences_once

    try:
        await asyncio.to_thread(sync_audiences_once, 5)
        await asyncio.to_thread(process_room_reductions_once, 5)
        await asyncio.to_thread(process_refreshes_once, 5)
    except Exception as exc:
        logger.warning("member_channel_maintenance_failed error_code=%s", type(exc).__name__)


def _maintain_chat_accounts():
    from community_chat.account_bans import process_account_ban_revocations
    process_account_ban_revocations()
    outcome = discover_grants_if_due()
    _record_discovery_heartbeat(outcome)
    return outcome


def _record_discovery_heartbeat(outcome):
    """Aggregate turns from either entrypoint and write no more than every 5 s."""
    global _discovery_heartbeat_at, _discovery_completed, _discovery_failed, _discovery_error
    global _discovery_heartbeat_inflight
    if not message_sync_enabled():
        return
    with _discovery_heartbeat_lock:
        if outcome is not None:
            _discovery_completed += outcome.completed
            _discovery_failed += outcome.failed
            _discovery_error = outcome.error_code
        now = time.monotonic()
        if _discovery_heartbeat_inflight or now - _discovery_heartbeat_at < 5:
            return
        snapshot = (_discovery_completed, _discovery_failed, _discovery_error)
        _discovery_heartbeat_inflight = True
        _discovery_heartbeat_at = now
        _discovery_completed = _discovery_failed = 0
        _discovery_error = ""
    try:
        heartbeat(WORKER_ID, "discovery", completed=snapshot[0],
                  failed=snapshot[1], error_code=snapshot[2])
    except Exception:
        with _discovery_heartbeat_lock:
            _discovery_completed += snapshot[0]
            _discovery_failed += snapshot[1]
            _discovery_error = _discovery_error or snapshot[2]
            _discovery_heartbeat_at = 0.0
        raise
    finally:
        with _discovery_heartbeat_lock:
            _discovery_heartbeat_inflight = False
