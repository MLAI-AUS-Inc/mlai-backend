"""Durable delivery of private boost moderation incidents."""

import hashlib
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from integrations.services.slack import SlackService

from .boost_verification import ROOM, SLACK_ROOM, WORKSPACE, moderation_enabled, record_alert
from .models import BoostModerationWork

logger = logging.getLogger(__name__)


def alert_destination(client):
    channel = settings.BOOST_MODERATION_ALERT_SLACK_CHANNEL_ID
    if not re.fullmatch(r"[CG][A-Z0-9]+", channel) or channel == SLACK_ROOM:
        raise ValueError("Missing private boost moderation alert destination")
    auth = client.auth_test()
    if auth.get("team_id") != WORKSPACE or not auth.get("user_id"):
        raise ValueError("Boost alert identity is outside MLAI Slack")
    info = client.conversations_info(channel=channel)["channel"]
    if (
        info.get("id") != channel or not info.get("is_private") or not info.get("is_member")
        or any(info.get(key) for key in (
            "is_archived", "is_shared", "is_org_shared", "is_ext_shared", "is_pending_ext_shared",
        ))
    ):
        raise ValueError("Boost alerts require a private, unshared channel")
    return channel, auth["user_id"]


def _find_sent(client, channel, actor, marker, oldest):
    cursor = None
    for _ in range(5):
        response = client.conversations_history(channel=channel, oldest=oldest, limit=100, cursor=cursor)
        for message in response["messages"]:
            if message.get("user") == actor and marker in message.get("text", ""):
                return message["ts"]
        cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            if response.get("has_more"):
                raise ValueError("Boost alert history coverage is incomplete")
            return None
    raise ValueError("Boost alert history exceeds the bounded retry window")


@transaction.atomic
def _claim():
    work = BoostModerationWork.objects.select_for_update(skip_locked=True).filter(
        kind="alert", state__in=("pending", "sending"), due_at__lte=timezone.now(),
    ).order_by("due_at", "pk").first()
    if work is not None:
        work.state = "sending"
        work.attempts += 1
        work.due_at = timezone.now() + timedelta(minutes=2)
        work.save(update_fields=["state", "attempts", "due_at", "updated_at"])
    return work


def _reference(data):
    reference = data["reference"]
    if data["source"] == "chat" and re.fullmatch(r"[0-9a-f]{64}", reference):
        return f"<https://chat.mlai.au/channels/{ROOM}?messageId={reference}|Chat post>"
    if data["source"] == "slack" and re.fullmatch(r"\d{8,}\.\d+", reference):
        return f"<https://app.slack.com/archives/{SLACK_ROOM}/p{reference.replace('.', '')}|Slack post>"
    return "Boost moderation service"


def deliver_ready():
    if not moderation_enabled():
        return
    # A debit that committed before a relay crash still gets tracked. An
    # uncertain outcome stays open until the relay confirms storage or refund.
    for work in BoostModerationWork.objects.filter(
        kind="native", state="awaiting_event", due_at__lte=timezone.now(),
    ).order_by("due_at")[:10]:
        with transaction.atomic():
            work = BoostModerationWork.objects.select_for_update().get(pk=work.pk)
            if work.state != "awaiting_event":
                continue
            record_alert("chat", work.key.rsplit(":", 1)[-1], "publication_unconfirmed")
            work.due_at = timezone.now() + timedelta(hours=1)
            work.save(update_fields=["due_at", "updated_at"])
    work = _claim()
    if work is None:
        return
    guard = BoostModerationWork.objects.filter(pk=work.pk, state="sending", attempts=work.attempts)
    try:
        client = SlackService.get_client()
        channel, actor = alert_destination(client)
        marker = "Incident " + hashlib.sha256(work.key.encode()).hexdigest()[:16]
        resolution = work.data.get("resolution")
        text = f"Boost moderation · {_reference(work.data)} · {work.data['reason'].replace('_', ' ')}"
        if resolution:
            text += f"\nResolved · {resolution}"
        text += f"\n{marker}"
        provider_ts = work.data.get("notification_id")
        if not provider_ts and work.attempts > 1:
            provider_ts = _find_sent(client, channel, actor, marker, str(work.created_at.timestamp()))
        if provider_ts and resolution:
            client.chat_update(channel=channel, ts=provider_ts, text=text)
        elif not provider_ts:
            provider_ts = client.chat_postMessage(
                channel=channel, text=text, unfurl_links=False, unfurl_media=False,
            ).get("ts")
        if not provider_ts:
            raise ValueError("Slack did not confirm alert delivery")
    except Exception as error:
        logger.warning("Boost alert delivery pending id=%s error=%s", work.pk, type(error).__name__)
        guard.update(due_at=timezone.now() + timedelta(seconds=min(900, 30 * work.attempts)))
        return
    with transaction.atomic():
        current = guard.select_for_update().first()
        if current is not None:
            current.data = {**current.data, "notification_id": provider_ts}
            current.state = "pending" if current.data.get("resolution") != resolution else "delivered"
            current.due_at = timezone.now()
            current.save(update_fields=["state", "data", "due_at", "updated_at"])
