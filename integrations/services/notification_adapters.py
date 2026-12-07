from __future__ import annotations

import base64
import html
import hmac
import hashlib
import json
import logging
import re
from datetime import timedelta
from urllib.parse import urlencode, urlparse
from typing import Any, Optional

from django.conf import settings
from integrations import system_mail
from django.core import signing
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import mark_safe

from content_factory.models import (
    AutomationRun,
    AutomationRunStatus,
    ContentFactoryJob,
    NotificationChannel,
    NotificationChannelType,
    NotificationConsentState,
    NotificationDelivery,
    NotificationDeliveryStatus,
    ResearchAutomation,
    ResearchAutomationStatus,
)
from integrations import http_client
from integrations.services.article_notification_policy import should_deliver_automation_event
from integrations.services.article_generation import (
    CONTENT_FACTORY_REQUEST_SOURCE,
    confirm_topic,
    set_article_delivery_mode,
)
from integrations.services.slack import SlackService
from system_email.layouts import render_transactional_email


logger = logging.getLogger(__name__)

NOTIFICATION_CONTEXT_KEYS = {
    "automation_id",
    "automation_run_id",
    "channel_type",
    "channel_route_id",
    "recipient_user_id",
    # B23: "scheduled" for a nightly slot, "manual" for "Run today now". Content
    # Factory completes an empty scheduled night instead of failing it.
    "automation_trigger",
}
AUTOMATION_ACTION_SALT = "content-factory-research-automation-action"
DEFAULT_ACTION_MAX_AGE_SECONDS = 14 * 24 * 60 * 60
DEFAULT_EMAIL_ACTION_MAX_AGE_SECONDS = 48 * 60 * 60


def normalize_notification_context(value: Optional[dict[str, Any]]) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, str] = {}
    for key in sorted(NOTIFICATION_CONTEXT_KEYS):
        raw = value.get(key)
        if raw is None:
            continue
        text = str(raw).strip()
        if text:
            normalized[key] = text
    return normalized


def notification_context_for_run(run: AutomationRun) -> dict[str, str]:
    channel = run.automation.notification_channel
    recipient_user_id = str(run.automation.user_id or channel.user_id or "").strip()
    return {
        "automation_id": str(run.automation_id),
        "automation_run_id": str(run.id),
        "channel_type": channel.channel_type,
        "channel_route_id": str(channel.id),
        "recipient_user_id": recipient_user_id,
        "automation_trigger": automation_trigger_for_run(run),
    }


def automation_trigger_for_run(run: AutomationRun) -> str:
    """``scheduled`` for a nightly slot, ``manual`` for a founder's "Run today now"."""
    from .research_automations import MANUAL_SLOT_BASE
    return "manual" if int(run.slot_index or 0) >= MANUAL_SLOT_BASE else "scheduled"


def resolve_automation_run(context: Optional[dict[str, Any]]) -> Optional[AutomationRun]:
    normalized = normalize_notification_context(context)
    run_id = normalized.get("automation_run_id")
    if not run_id:
        return None
    return (
        AutomationRun.objects.select_related(
            "automation",
            "automation__organization",
            "automation__user",
            "automation__notification_channel",
            "automation__notification_channel__user",
            "automation__notification_channel__provider_connection",
        )
        .filter(id=run_id)
        .first()
    )


def resolve_automation_run_for_callback(data: dict[str, Any]) -> Optional[AutomationRun]:
    """Resolve the automation run for a terminal article callback.

    Prefer the routing context, but fall back to the article job id. The
    deferred hosted-preview path in content-factory can emit article_review_ready
    without notification_context (it fires after finalize, from the platform
    callback, and only the runner's finalize-time payload carries the context);
    without this fallback the review link never reaches the founder's channel and
    the automation run is later swept to failed with content_factory_timeout.
    """
    run = resolve_automation_run(data.get("notification_context"))
    if run is not None:
        return run
    job_id = _callback_job_id(data)
    if not job_id:
        return None
    return (
        AutomationRun.objects.select_related(
            "automation",
            "automation__organization",
            "automation__user",
            "automation__notification_channel",
            "automation__notification_channel__user",
            "automation__notification_channel__provider_connection",
        )
        .filter(article_content_factory_run_id=job_id)
        .order_by("-updated_at")
        .first()
    )


def _callback_job_id(data: dict[str, Any]) -> str:
    return str(data.get("job_id") or data.get("run_id") or "").strip()


def _topic_options(data: dict[str, Any]) -> list[dict[str, Any]]:
    selection = data.get("selection") if isinstance(data.get("selection"), dict) else {}
    options = selection.get("options") if isinstance(selection.get("options"), list) else []
    if not options and selection.get("selected_keyword"):
        options = [selection]
    return [option for option in options[:4] if isinstance(option, dict)]


def _option_keyword(option: dict[str, Any]) -> str:
    return str(option.get("keyword") or option.get("selected_keyword") or "").strip()


def _option_title(option: dict[str, Any]) -> str:
    return str(option.get("suggested_title") or _option_keyword(option) or "Untitled topic").strip()


def _action_token(run: AutomationRun, action: str, **kwargs: Any) -> str:
    payload = {
        "automation_run_id": str(run.id),
        "action": action,
        **kwargs,
    }
    return signing.dumps(payload, salt=AUTOMATION_ACTION_SALT)


def build_action_url(
    run: AutomationRun,
    action: str,
    *,
    confirmation_required: bool = False,
    **kwargs: Any,
) -> str:
    base_url = str(getattr(settings, "DEFAULT_BACKEND_URL", "") or "").rstrip("/")
    path = reverse("content_factory_automation_action")
    if confirmation_required:
        # Email security scanners commonly prefetch links. Stamp the safety
        # requirement inside the signed payload so a GET can only render the
        # confirmation page; the explicit POST performs the mutation.
        kwargs["confirmation_required"] = True
    token = _action_token(run, action, **kwargs)
    return f"{base_url}{path}?{urlencode({'token': token})}"


def _active_channels_for_run(run: AutomationRun) -> list[NotificationChannel]:
    """ACTIVE, delivery-enabled channels for the automation's org, primary first.

    This is the single seam for delivery targeting. A channel is a delivery
    target only when it is both consented (consent_state=ACTIVE) and selected by
    the user (delivery_enabled=True); unchecking a channel in the UI clears
    delivery_enabled without touching consent, so it drops out here.
    """
    primary_id = run.automation.notification_channel_id
    channels = list(
        NotificationChannel.objects.filter(
            organization_id=run.automation.organization_id,
            consent_state=NotificationConsentState.ACTIVE,
            delivery_enabled=True,
        )
    )
    channels.sort(key=lambda channel: (channel.id != primary_id, str(channel.channel_type), str(channel.route_id)))
    return channels


def automation_billing_actor_slack_id(automation) -> str:
    """Slack id of the wallet owner for Roo-points billing on this automation.

    Roo-points wallets are keyed by Slack id. The channel owner (the founder who
    verified the number/email) is the payer; fall back to the automation owner.
    Without a Slack id the founder's canonical ``mlai_user:<id>`` actor is used
    (DAILY_RESEARCH_BILL_WITHOUT_SLACK_ENABLED). Returns "" only when there is
    no user at all — harmless for free-listed domains, and surfaced as a clear
    failure for paying ones at dispatch.
    """
    candidates = (
        getattr(automation.notification_channel, "user", None),
        getattr(automation, "user", None),
    )
    for user in candidates:
        slack_id = str(getattr(user, "slack_id", "") or "").strip()
        if slack_id:
            return slack_id
    if getattr(settings, "DAILY_RESEARCH_BILL_WITHOUT_SLACK_ENABLED", True):
        # Founders who chose email or WhatsApp often never linked Slack. Their
        # wallet is still their MLAI account, addressed by its canonical actor
        # id, which the Roo points charge accepts for that same user.
        from core.actor_ids import preferred_actor_id_for_user

        for user in candidates:
            if user is not None and getattr(user, "pk", None):
                return preferred_actor_id_for_user(user)
    return ""


def _delivery_for_event(
    *,
    run: AutomationRun,
    channel: NotificationChannel,
    event_type: str,
    request_payload: dict[str, Any],
) -> tuple[NotificationDelivery, bool]:
    delivery, created = NotificationDelivery.objects.get_or_create(
        automation_run=run,
        channel=channel,
        event_type=event_type,
        idempotency_key=f"{run.id}:{channel.id}:{event_type}",
        defaults={
            "status": NotificationDeliveryStatus.PENDING,
            "request_payload": request_payload,
        },
    )
    if not created and delivery.request_payload != request_payload:
        delivery.request_payload = request_payload
        delivery.save(update_fields=["request_payload", "updated_at"])
    return delivery, created


def record_delivery_status(
    delivery: NotificationDelivery,
    *,
    status: str,
    provider_message_id: str = "",
    response_payload: Optional[dict[str, Any]] = None,
    error: str = "",
) -> NotificationDelivery:
    delivery.status = status
    delivery.provider_message_id = str(provider_message_id or "").strip()
    delivery.response_payload = response_payload or {}
    delivery.last_error = str(error or "").strip()
    if status == NotificationDeliveryStatus.SENT:
        delivery.delivered_at = timezone.now()
    delivery.save(
        update_fields=[
            "status",
            "provider_message_id",
            "response_payload",
            "last_error",
            "delivered_at",
            "updated_at",
        ]
    )
    return delivery


def _article_performance_digest(run: AutomationRun) -> Optional[dict[str, Any]]:
    """Latest article-performance digest for the automation's org, or None.

    Imported lazily: content_analytics.services.report_notifications imports
    this module at load time, so a top-level import back into content_analytics
    would be circular. Any failure degrades to a topics-only reminder — the
    daily message must never be lost to an analytics hiccup.
    """
    try:
        from content_analytics.services.report_digest import latest_report_digest

        return latest_report_digest(run.automation.organization)
    except Exception:
        logger.warning(
            "Article performance digest unavailable for run %s", run.id, exc_info=True
        )
        return None


def _performance_text_lines(digest: Optional[dict[str, Any]]) -> list[str]:
    if not digest:
        return []
    lines = [
        f"Article performance for {digest.get('domain')} (last {digest.get('window_days')} days):",
        str(digest.get("summary_line") or ""),
    ]
    top_pages = digest.get("top_pages") or []
    if top_pages:
        lines.append("Top pages:")
        for page in top_pages:
            lines.append(f"{page.get('rank')}. {page.get('title')} — {page.get('summary')}")
    attention_pages = digest.get("attention_pages") or []
    if attention_pages:
        lines.append("Needs attention:")
        for page in attention_pages:
            lines.append(f"- {page.get('title')} — {page.get('summary')}")
        extra = int(digest.get("extra_attention_count") or 0)
        if extra:
            lines.append(f"(+{extra} more in the full brief)")
    brief = str(digest.get("brief_url") or "")
    if brief:
        lines.append(f"Full brief: {brief}")
    lines.append("")
    return lines


def _performance_slack_blocks(digest: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    if not digest:
        return []
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*Article performance — {digest.get('domain')}* "
                    f"(last {digest.get('window_days')} days)\n{digest.get('summary_line')}"
                ),
            },
        }
    ]
    top_pages = digest.get("top_pages") or []
    if top_pages:
        page_lines = [
            f"{page.get('rank')}. *{page.get('title')}* — {page.get('summary')}"
            for page in top_pages
        ]
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*Top pages*\n" + "\n".join(page_lines)},
            }
        )
    attention_pages = digest.get("attention_pages") or []
    if attention_pages:
        attention_lines = [
            f"• *{page.get('title')}* — {page.get('summary')}" for page in attention_pages
        ]
        extra = int(digest.get("extra_attention_count") or 0)
        if extra:
            attention_lines.append(f"…and {extra} more in the full brief.")
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Needs attention*\n" + "\n".join(attention_lines),
                },
            }
        )
    brief = str(digest.get("brief_url") or "")
    if brief:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"<{brief}|Open the full brief>"}],
            }
        )
    blocks.append({"type": "divider"})
    return blocks


def _performance_email_html(digest: Optional[dict[str, Any]]) -> str:
    if not digest:
        return ""
    domain = html.escape(str(digest.get("domain") or ""))
    summary = html.escape(str(digest.get("summary_line") or ""))
    parts = [
        f"<p><strong>Article performance for {domain}</strong> — "
        f"last {int(digest.get('window_days') or 0)} days: {summary}</p>"
    ]
    top_pages = digest.get("top_pages") or []
    if top_pages:
        items = []
        for page in top_pages:
            title = html.escape(str(page.get("title") or ""))
            page_summary = html.escape(str(page.get("summary") or ""))
            url = _email_link_url(page.get("url"), https_only=True)
            title_html = (
                f'<a href="{html.escape(url)}">{title}</a>' if url else f"<strong>{title}</strong>"
            )
            items.append(f"<li>{title_html} — {page_summary}</li>")
        parts.append(f"<p><strong>Top pages</strong></p><ol>{''.join(items)}</ol>")
    attention_pages = digest.get("attention_pages") or []
    if attention_pages:
        items = []
        for page in attention_pages:
            title = html.escape(str(page.get("title") or ""))
            page_summary = html.escape(str(page.get("summary") or ""))
            items.append(f"<li><strong>{title}</strong> — {page_summary}</li>")
        extra = int(digest.get("extra_attention_count") or 0)
        if extra:
            items.append(f"<li>…and {extra} more in the full brief.</li>")
        parts.append(f"<p><strong>Needs attention</strong></p><ul>{''.join(items)}</ul>")
    brief = _email_link_url(digest.get("brief_url"), https_only=True)
    if brief:
        parts.append(f'<p><a href="{html.escape(brief)}">Open the full brief</a></p>')
    parts.append("<hr>")
    return "".join(parts)


def _performance_message_data(digest: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Customer.io message_data block; available=False keeps Liquid guards simple."""
    if not digest:
        return {"available": False}
    return {
        "available": True,
        "report_date": str(digest.get("report_date") or ""),
        "window_days": int(digest.get("window_days") or 0),
        "human_visits": int(digest.get("human_visits") or 0),
        "visits_delta_display": str(digest.get("visits_delta_display") or ""),
        "engaged_rate_display": str(digest.get("engaged_rate_display") or ""),
        "cta_clickers": int(digest.get("cta_clickers") or 0),
        "conversion_display": str(digest.get("conversion_display") or ""),
        "summary_line": str(digest.get("summary_line") or ""),
        "top_pages": [
            {
                "rank": int(page.get("rank") or 0),
                "title": str(page.get("title") or ""),
                "url": str(page.get("url") or ""),
                "summary": str(page.get("summary") or ""),
            }
            for page in (digest.get("top_pages") or [])
        ],
        "attention_pages": [
            {
                "title": str(page.get("title") or ""),
                "url": str(page.get("url") or ""),
                "summary": str(page.get("summary") or ""),
            }
            for page in (digest.get("attention_pages") or [])
        ],
        "extra_attention_count": int(digest.get("extra_attention_count") or 0),
        "brief_url": str(digest.get("brief_url") or ""),
    }


def _topic_cards(run: AutomationRun, data: dict[str, Any], *, confirmation_required: bool = False):
    """The shared topic cards (content_factory.topic_choice_message) for one run."""
    from content_factory.topic_choice_message import cards_from_topics

    return cards_from_topics(
        _topic_options(data),
        lambda index, _option: build_action_url(
            run,
            "approve_topic",
            option_index=index,
            confirmation_required=confirmation_required,
        ),
    )


def _topic_intro(run: AutomationRun, data: dict[str, Any]) -> str:
    domain = data.get("domain") or run.automation.organization.domain
    return f"Here are today's top 3 article topics for {domain}. Pick one and we'll write it."


def _plain_topic_message(
    run: AutomationRun,
    data: dict[str, Any],
    channel: Optional[NotificationChannel] = None,
    *,
    confirmation_required: bool = False,
    digest: Optional[dict[str, Any]] = None,
) -> str:
    from content_factory.topic_choice_message import render_text

    lines = _performance_text_lines(digest)
    body = render_text(
        _topic_cards(run, data, confirmation_required=confirmation_required),
        intro=_topic_intro(run, data),
        footer=f"Pause these notifications: {_unsubscribe_url(run, channel)}",
    )
    return "\n".join([*lines, body])


def _unsubscribe_url(run: AutomationRun, channel: Optional[NotificationChannel] = None) -> str:
    if channel is not None:
        return build_action_url(
            run,
            "unsubscribe",
            channel_id=str(channel.id),
            confirmation_required=channel.channel_type == NotificationChannelType.EMAIL,
        )
    return build_action_url(run, "unsubscribe")


def _topic_email_html(
    run: AutomationRun,
    data: dict[str, Any],
    channel: Optional[NotificationChannel] = None,
    digest: Optional[dict[str, Any]] = None,
) -> str:
    from content_factory.topic_choice_message import render_email_html

    domain = str(data.get("domain") or run.automation.organization.domain or "your site")
    content = mark_safe(
        _performance_email_html(digest)
        + render_email_html(
            _topic_cards(run, data, confirmation_required=True),
            intro=_topic_intro(run, data),
        )
    )
    return render_transactional_email(
        title="Pick your next article",
        preheader=f"Your top 3 article topics for {domain}, with search trends.",
        content_html=content,
        unsubscribe_url=_unsubscribe_url(run, channel),
    )


def _recipient_first_name(run: AutomationRun) -> str:
    user = run.automation.user or run.automation.notification_channel.user
    if user is None:
        return ""
    return str(getattr(user, "first_name", "") or "").strip()


def _email_link_url(value: Any, *, https_only: bool = False) -> str:
    """Allow only absolute web URLs with no credentials into email markup."""
    raw = str(value or "").strip()
    if not raw or len(raw) > 4096:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    schemes = {"https"} if https_only else {"http", "https"}
    if parsed.scheme not in schemes or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return raw


def _topic_email_message_data(
    run: AutomationRun,
    data: dict[str, Any],
    channel: Optional[NotificationChannel] = None,
    digest: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """message_data for the Customer.io daily-topics transactional template.

    Field names match docs/customerio-daily-topics-email.html. Each topic's
    confirm_url is a signed confirmation landing page. Its GET is read-only so
    email link scanners cannot start an article; an explicit POST approves the
    topic through the same endpoint used by the other channels.
    """
    domain = str(data.get("domain") or run.automation.organization.domain or "your site")
    topics: list[dict[str, Any]] = []
    for index, option in enumerate(_topic_options(data)):
        topics.append(
            {
                "rank": index + 1,
                "keyword": _option_keyword(option),
                "display_title": str(option.get("display_title") or _option_title(option)),
                "volume_display": str(option.get("volume_display") or ""),
                "difficulty": option.get("difficulty"),
                "opportunity_index": option.get("opportunity_index"),
                "tier_label": str(option.get("tier_label") or ""),
                "ai_volume_display": str(option.get("ai_volume_display") or ""),
                "why_recommended": str(option.get("why_recommended") or option.get("explanation") or ""),
                "recommended": bool(option.get("recommended")),
                "trend_source_label": str(option.get("trend_source_label") or ""),
                "trend_period_label": str(option.get("trend_period_label") or ""),
                "trend_summary": str(option.get("trend_summary") or ""),
                "trend_percent": option.get("trend_percent"),
                "chart_url": _email_link_url(option.get("chart_url"), https_only=True),
                "chart_alt": str(option.get("chart_alt") or ""),
                "confirm_url": build_action_url(
                    run,
                    "approve_topic",
                    option_index=index,
                    confirmation_required=True,
                ),
            }
        )
    return {
        "first_name": _recipient_first_name(run),
        "domain": domain,
        "analytics": _performance_message_data(digest),
        "topics": topics,
        "unsubscribe_url": _unsubscribe_url(run, channel),
    }


WHATSAPP_TOPIC_TITLE_SLOTS = 3


def _whatsapp_topic_analytics_content_sid() -> str:
    return str(getattr(settings, "TWILIO_WHATSAPP_TOPIC_ANALYTICS_CONTENT_SID", "") or "").strip()


def _whatsapp_topic_title(card) -> str:
    """A template title slot carrying the trend, since the template text is fixed.

    The approved template only takes free-text variables, so the trend facts
    ride inside each topic's slot: "Title (Rising ↑ +42%, 1.2k searches a month)".
    """
    facts = [fact for fact in (card.trend_label, card.volume_label) if fact]
    title = card.title[:110]
    return f"{title} ({', '.join(facts)})" if facts else title


def _whatsapp_topic_variables(
    run: AutomationRun,
    data: dict[str, Any],
    digest: Optional[dict[str, Any]] = None,
) -> dict[str, str]:
    """ContentVariables for the approved daily-topics template.

    Legacy template contract: {{1}} domain, {{2}}-{{4}} topic titles (daily
    runs request 3 topics). When the analytics-lead template is configured the
    contract becomes {{1}} domain, {{2}} article-performance summary,
    {{3}}-{{5}} topic titles — the variable shape must follow the ContentSid
    the send will use. Twilio rejects sends with missing declared variables,
    so absent options are padded with "-"; extras beyond the slots are cut.
    """
    domain = str(data.get("domain") or run.automation.organization.domain or "your site")
    titles = [_whatsapp_topic_title(card) for card in _topic_cards(run, data)]
    while len(titles) < WHATSAPP_TOPIC_TITLE_SLOTS:
        titles.append("-")
    variables = {"1": domain}
    first_topic_slot = 2
    if _whatsapp_topic_analytics_content_sid():
        summary = str((digest or {}).get("summary_line") or "").strip()
        variables["2"] = summary or "No measured visits yet."
        first_topic_slot = 3
    for index, title in enumerate(titles[:WHATSAPP_TOPIC_TITLE_SLOTS], start=first_topic_slot):
        variables[str(index)] = title or "-"
    return variables


def _topic_slack_blocks(
    run: AutomationRun,
    data: dict[str, Any],
    channel: Optional[NotificationChannel] = None,
    digest: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    from content_factory.topic_choice_message import render_slack_blocks

    blocks: list[dict[str, Any]] = _performance_slack_blocks(digest)
    topic_blocks = render_slack_blocks(_topic_cards(run, data), intro=_topic_intro(run, data))
    # Keep the interactive approve values the Slack handler resolves.
    for block in topic_blocks:
        accessory = block.get("accessory") if isinstance(block, dict) else None
        if isinstance(accessory, dict) and str(accessory.get("action_id", "")).startswith("topic_choice_pick_"):
            index = int(accessory["action_id"].rsplit("_", 1)[1])
            accessory["value"] = f"automation_approve:{run.id}:{index}"
            accessory["action_id"] = f"automation_approve_topic_{index}"
    return blocks + topic_blocks


def _delivery_mode_text(run: AutomationRun, data: dict[str, Any]) -> str:
    domain = data.get("domain") or run.automation.organization.domain
    lines = [f"Choose how to deliver the article for {domain}:"]
    for mode, label in (
        ("content_only", "Send content only"),
        ("review_draft", "Open a review draft"),
        ("publish_code", "Publish code"),
    ):
        lines.append(f"{label}: {build_action_url(run, 'delivery_mode', delivery_mode=mode)}")
    return "\n".join(lines)


def _founder_tools_run_url(run_id: str, *, expanded_review: bool = False) -> str:
    """Review page for a content-factory run: founder-tools resolves :runId
    to the same id the callbacks carry as job_id/run_id."""
    run_id = str(run_id or "").strip()
    base_url = str(getattr(settings, "FOUNDER_TOOLS_URL", "") or "").rstrip("/")
    if not run_id or not base_url:
        return ""
    url = f"{base_url}/founder-tools/marketing/runs/{run_id}"
    if expanded_review:
        url = f"{url}?{urlencode({'articleStep': 'review', 'reviewMode': 'expanded'})}"
    from founder_tools.my_startup.links import marketing_delivery_url
    return marketing_delivery_url(url)


def _content_ready_message(run: AutomationRun, data: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    domain = data.get("domain") or run.automation.organization.domain
    title = data.get("title") or data.get("topic") or "Article"
    # publish_pr_url is a relative content-factory API path, not a browsable
    # link — only render pull-request lines for absolute URLs.
    pr_url = str(data.get("pr_url") or data.get("publish_pr_url") or "")
    preview_url = str(data.get("preview_url") or data.get("primary_review_url") or "")
    review_url = _founder_tools_run_url(run.article_content_factory_run_id or _callback_job_id(data))
    links = []
    if review_url:
        links.append(("Review and approve", review_url))
    if preview_url:
        links.append(("Preview", preview_url))
    if pr_url.startswith("http"):
        links.append(("Pull request", pr_url))
    return f"{title} is ready for {domain}.", links


def _review_ready_url(run: AutomationRun, data: dict[str, Any]) -> str:
    return _founder_tools_run_url(
        run.article_content_factory_run_id or _callback_job_id(data),
        expanded_review=True,
    )


def _review_ready_text(
    run: AutomationRun,
    data: dict[str, Any],
    channel: Optional[NotificationChannel] = None,
) -> str:
    domain = str(data.get("domain") or run.automation.organization.domain or "your site")
    title = str(data.get("title") or data.get("topic") or "Article")
    review_url = _review_ready_url(run, data)
    lines = [f"{title} is ready for {domain}."]
    if review_url:
        lines.extend(["", f"Review and approve: {review_url}"])
    if channel and channel.channel_type in {NotificationChannelType.EMAIL, NotificationChannelType.SLACK}:
        lines.extend(["", f"Manage notifications: {_unsubscribe_url(run, channel)}"])
    return "\n".join(lines)


def _review_ready_email_html(
    run: AutomationRun,
    data: dict[str, Any],
    channel: Optional[NotificationChannel] = None,
) -> str:
    domain = str(data.get("domain") or run.automation.organization.domain or "your site")
    title = str(data.get("title") or data.get("topic") or "Article")
    review_url = _review_ready_url(run, data)
    from content_factory.topic_choice_message import article_screenshot_url, screenshot_email_html

    return render_transactional_email(
        title="Your article is ready to review",
        paragraphs=(f"{title} is ready for {domain}.",),
        content_html=screenshot_email_html(article_screenshot_url(data), title=title, link=review_url),
        action_label="Review article",
        action_url=review_url,
        secondary_links=((review_url, review_url),) if review_url else (),
        unsubscribe_url=_unsubscribe_url(run, channel),
        unsubscribe_label="Manage notifications",
    )


def _review_ready_slack_blocks(
    run: AutomationRun,
    data: dict[str, Any],
    channel: Optional[NotificationChannel] = None,
) -> list[dict[str, Any]]:
    domain = str(data.get("domain") or run.automation.organization.domain or "your site")
    title = str(data.get("title") or data.get("topic") or "Article")
    review_url = _review_ready_url(run, data)
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{title}* is ready for *{domain}*.",
            },
        }
    ]
    from content_factory.topic_choice_message import article_screenshot_url

    screenshot = article_screenshot_url(data)
    if screenshot:
        blocks.append({"type": "image", "image_url": screenshot, "alt_text": f"Screenshot of {title}"[:2000]})
    if review_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Review article", "emoji": True},
                        "url": review_url,
                        "action_id": "review_ready_open_article",
                    }
                ],
            }
        )
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"<{_unsubscribe_url(run, channel)}|Manage notifications>",
                }
            ],
        }
    )
    return blocks


def _whatsapp_review_variables(run: AutomationRun, data: dict[str, Any]) -> dict[str, str]:
    """Variables for the review-ready utility template.

    Template contract: {{1}} title, {{2}} domain, {{3}} expanded review URL.
    The approved template must include the fixed `Reply STOP to opt out.` footer.
    """
    return {
        "1": str(data.get("title") or data.get("topic") or "Article"),
        "2": str(data.get("domain") or run.automation.organization.domain or "your site"),
        "3": _review_ready_url(run, data),
    }


def _error_text(run: AutomationRun, data: dict[str, Any]) -> str:
    domain = data.get("domain") or run.automation.organization.domain
    error = data.get("error") or data.get("error_message") or "Unknown error"
    return f"Research or article generation failed for {domain}: {error}"


def _send_slack(channel: NotificationChannel, *, text: str, blocks: Optional[list] = None) -> tuple[bool, str, dict]:
    route_id = str(channel.route_id or "").strip()
    if not route_id:
        return False, "", {"error": "missing_slack_route_id"}
    sent, message_ts = SlackService.send_dm(route_id, text, blocks=blocks)
    return sent, str(message_ts or ""), {"message_ts": message_ts or ""}


def _customerio_client():
    from customerio import APIClient

    api_key = str(getattr(settings, "CUSTOMERIO_API_KEY", "") or "").strip()
    return APIClient(api_key) if api_key else None


def _send_email_via_customerio(
    channel: NotificationChannel,
    *,
    subject: str,
    text: str,
    html_body: str,
    message_data: Optional[dict[str, Any]] = None,
    transactional_message_id: str = "",
) -> tuple[bool, str, dict]:
    client = _customerio_client()
    if client is None:
        return False, "", {"error": "CUSTOMERIO_API_KEY is not configured"}
    to_email = str(channel.route_id or "").strip()
    request_body: dict[str, Any] = {
        "to": to_email,
        "tracked": False,
        # Customer.io requires a person identifier; route by user id when the
        # channel is user-linked (matches core/email_utils magic-link sends).
        "identifiers": {"id": str(channel.user_id)} if channel.user_id else {"email": to_email},
    }
    if transactional_message_id and message_data is not None:
        # Render through a Customer.io transactional template (Liquid + message_data).
        # Subject/body live in the template, so we send neither here.
        request_body["transactional_message_id"] = str(transactional_message_id)
        request_body["message_data"] = message_data
    else:
        # Inline raw body (no template configured): subject/body shipped directly.
        request_body["subject"] = subject
        request_body["body"] = html_body
        request_body["body_plain"] = text
    from_email = str(getattr(settings, "CUSTOMERIO_FROM_EMAIL", "") or "").strip()
    if from_email:
        request_body["from"] = from_email
    try:
        with system_mail.observe("customerio") as attempt:
            response = client.send_email(request_body)
            attempt.accepted(response)
    except Exception as exc:
        return False, "", {"error": str(exc)}
    response_payload = response if isinstance(response, dict) else {"response": str(response)}
    return True, str(response_payload.get("delivery_id") or ""), response_payload


def _send_email_via_resend(
    channel: NotificationChannel,
    *,
    subject: str,
    text: str,
    html_body: str,
    idempotency_key: str,
) -> tuple[bool, str, dict]:
    api_key = system_mail.resend_key()
    from_email = system_mail.sender()
    to_email = str(channel.route_id or "").strip()
    if not api_key:
        return False, "", {"error": "RESEND_API_KEY is not configured"}
    payload = {
        "from": from_email,
        "to": [to_email],
        "subject": subject,
        "text": text,
        "html": html_body,
    }
    with system_mail.observe("resend") as attempt:
        response = http_client.post(
            "https://api.resend.com/emails",
            json=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Idempotency-Key": idempotency_key,
            },
            timeout=(3, 8),
        )
        try:
            response_payload = response.json()
        except ValueError:
            response_payload = {"text": response.text}
        if response.status_code >= 300:
            return False, "", response_payload
        identifier = str(response_payload.get("id") or "")
        attempt.accepted(response_payload)
        return True, identifier, response_payload


def _send_email_via_system_email(
    channel: NotificationChannel,
    *,
    message_key: str,
    subject: str,
    text: str,
    html_body: str,
    idempotency_key: str,
    unsubscribe_url: str = "",
) -> tuple[bool, str, dict]:
    from system_email import api as system_email
    from system_email.render import RenderedEmail
    from system_email.transport_resend import SystemEmailError

    try:
        result = system_email.send(
            message_key,
            to=str(channel.route_id or ""),
            idempotency_key=idempotency_key,
            prerendered=RenderedEmail(
                subject=subject,
                html=html_body,
                text=text,
            ),
            user_id=channel.user_id,
            unsubscribe_url=unsubscribe_url,
        )
    except SystemEmailError as exc:
        return False, "", {"error": exc.code, "retryable": exc.retryable}
    return True, result.provider_message_id, {"id": result.provider_message_id, "provider": "resend"}


# Automation event types whose email has a system_email message key.
SYSTEM_EMAIL_KEY_FOR_EVENT = {
    "review_ready": "article_review_ready",
    "content_ready": "article_content_ready",
    "topic_selection": "daily_research_topics",
    "research_empty": "daily_research_empty",
    "automation_paused_points": "daily_research_paused_points",
}


def _send_email(
    channel: NotificationChannel,
    *,
    subject: str,
    text: str,
    html_body: Optional[str],
    idempotency_key: str,
    message_data: Optional[dict[str, Any]] = None,
    transactional_message_id: str = "",
    message_key: str = "",
    unsubscribe_url: str = "",
) -> tuple[bool, str, dict]:
    """Send one notification email.

    Registered messages switched to Resend use the transactional domain.
    The ``all`` setting also keeps uncategorized notifications off Customer.io.
    """
    from system_email.api import resend_message_keys, routes_to_resend

    html_body = html_body or render_transactional_email(
        title=subject, paragraphs=(text,), unsubscribe_url=unsubscribe_url,
    )
    if message_key and routes_to_resend(message_key):
        return _send_email_via_system_email(
            channel,
            message_key=message_key,
            subject=subject,
            text=text,
            html_body=html_body,
            idempotency_key=idempotency_key,
            unsubscribe_url=unsubscribe_url,
        )
    if "all" not in resend_message_keys() and str(getattr(settings, "CUSTOMERIO_API_KEY", "") or "").strip():
        return _send_email_via_customerio(
            channel,
            subject=subject,
            text=text,
            html_body=html_body,
            message_data=message_data,
            transactional_message_id=transactional_message_id,
        )
    if system_mail.resend_key():
        return _send_email_via_resend(
            channel,
            subject=subject,
            text=text,
            html_body=html_body,
            idempotency_key=idempotency_key,
        )
    return False, "", {"error": "email_not_configured"}


def _whatsapp_address(number: str) -> str:
    """Twilio WhatsApp addressing: whatsapp:+E164 (route_ids are stored as +E164)."""
    text = str(number or "").strip()
    if not text:
        return ""
    if text.startswith("whatsapp:"):
        return text
    if not text.startswith("+"):
        text = "+" + text
    return f"whatsapp:{text}"


def twilio_credentials() -> tuple[str, str]:
    """The Twilio account SID and auth token; empty strings when unset."""
    return (
        str(getattr(settings, "TWILIO_ACCOUNT_SID", "") or "").strip(),
        str(getattr(settings, "TWILIO_AUTH_TOKEN", "") or "").strip(),
    )


def post_twilio_message(payload: dict[str, Any], *, account_sid: str, auth_token: str):
    """POST one message to Twilio's Messages API and return the raw response.

    Shared with the crm blast sender. Request errors propagate to the caller.
    """
    return http_client.post(
        f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json",
        data=payload,
        auth=(account_sid, auth_token),
        timeout=(3, 8),
    )


def _post_whatsapp_message(payload: dict[str, Any]) -> tuple[bool, str, dict]:
    account_sid, auth_token = twilio_credentials()
    if not account_sid or not auth_token:
        return False, "", {"error": "Twilio WhatsApp credentials are not configured"}
    response = post_twilio_message(payload, account_sid=account_sid, auth_token=auth_token)
    try:
        response_payload = response.json()
    except ValueError:
        response_payload = {"text": response.text}
    if response.status_code >= 300:
        return False, "", response_payload
    return True, str(response_payload.get("sid") or ""), response_payload


def send_whatsapp_text(to_number: str, text: str) -> tuple[bool, str, dict]:
    """Send a free-form WhatsApp text (delivers inside a 24h service window)."""
    return _post_whatsapp_message(
        {
            "From": _whatsapp_address(str(getattr(settings, "TWILIO_WHATSAPP_FROM", "") or "")),
            "To": _whatsapp_address(to_number),
            "Body": text,
        }
    )


def send_whatsapp_template(
    to_number: str,
    *,
    content_sid: str,
    content_variables: Optional[dict[str, str]] = None,
) -> tuple[bool, str, dict]:
    """Send an approved WhatsApp Content template (works outside the 24h window)."""
    payload = {
        "From": _whatsapp_address(str(getattr(settings, "TWILIO_WHATSAPP_FROM", "") or "")),
        "To": _whatsapp_address(to_number),
        "ContentSid": content_sid,
    }
    if content_variables:
        payload["ContentVariables"] = json.dumps(content_variables)
    return _post_whatsapp_message(payload)


def _send_whatsapp(
    channel: NotificationChannel,
    *,
    text: str,
    content_sid: str = "",
    content_variables: Optional[dict[str, str]] = None,
) -> tuple[bool, str, dict]:
    if content_sid:
        return send_whatsapp_template(
            channel.route_id,
            content_sid=content_sid,
            content_variables=content_variables,
        )
    return send_whatsapp_text(channel.route_id, f"{text}\n\nReply STOP to opt out.")


def _send_channel_delivery(
    *,
    run: AutomationRun,
    channel: NotificationChannel,
    delivery: NotificationDelivery,
    event_type: str,
    text: str,
    subject: Optional[str] = None,
    blocks: Optional[list] = None,
    html_body: Optional[str] = None,
    whatsapp_variables: Optional[dict[str, str]] = None,
    email_message_data: Optional[dict[str, Any]] = None,
    email_transactional_message_id: str = "",
) -> NotificationDelivery:
    if channel.consent_state != NotificationConsentState.ACTIVE:
        return record_delivery_status(
            delivery,
            status=NotificationDeliveryStatus.OPTED_OUT,
            error=f"Channel consent state is {channel.consent_state}",
        )

    try:
        if channel.channel_type == NotificationChannelType.SLACK:
            success, provider_id, response_payload = _send_slack(channel, text=text, blocks=blocks)
        elif channel.channel_type == NotificationChannelType.EMAIL:
            success, provider_id, response_payload = _send_email(
                channel,
                subject=subject or "Content research update",
                text=text,
                html_body=html_body,
                idempotency_key=delivery.idempotency_key,
                message_data=email_message_data,
                transactional_message_id=email_transactional_message_id,
                message_key=SYSTEM_EMAIL_KEY_FOR_EVENT.get(event_type, ""),
                unsubscribe_url=_unsubscribe_url(run, channel),
            )
        elif channel.channel_type == NotificationChannelType.WHATSAPP:
            content_sid = str(channel.provider_metadata.get(f"{event_type}_content_sid") or "").strip()
            if not content_sid and event_type == "topic_selection":
                # The analytics-lead template wins when configured; the
                # ContentVariables shape from _whatsapp_topic_variables keys
                # off the same setting so sid and variables stay in step.
                content_sid = _whatsapp_topic_analytics_content_sid() or str(
                    getattr(settings, "TWILIO_WHATSAPP_TOPIC_CONTENT_SID", "") or ""
                ).strip()
                if not content_sid:
                    # Business-initiated sends outside a 24h service window need an
                    # approved template; plain text only delivers inside a window.
                    logger.warning(
                        "WhatsApp topic Content template is not configured; attempting plain text for run %s",
                        run.id,
                    )
            elif not content_sid and event_type == "review_ready":
                content_sid = str(getattr(settings, "TWILIO_WHATSAPP_REVIEW_CONTENT_SID", "") or "").strip()
                if not content_sid:
                    logger.warning(
                        "WhatsApp review-ready Content template is not configured; attempting plain text for run %s",
                        run.id,
                    )
            success, provider_id, response_payload = _send_whatsapp(
                channel,
                text=text,
                content_sid=content_sid,
                content_variables=whatsapp_variables if content_sid else None,
            )
        else:
            success, provider_id, response_payload = False, "", {"error": f"Unsupported channel {channel.channel_type}"}
    except Exception as exc:
        logger.warning("Notification delivery failed for %s/%s: %s", run.id, event_type, exc)
        return record_delivery_status(
            delivery,
            status=NotificationDeliveryStatus.FAILED,
            error=str(exc),
        )

    if success:
        return record_delivery_status(
            delivery,
            status=NotificationDeliveryStatus.SENT,
            provider_message_id=provider_id,
            response_payload=response_payload,
        )
    return record_delivery_status(
        delivery,
        status=NotificationDeliveryStatus.FAILED,
        response_payload=response_payload,
        error=str(response_payload.get("error") or response_payload),
    )


def _fan_out_event(
    *,
    run: AutomationRun,
    event_type: str,
    request_payload: dict[str, Any],
    build_kwargs,
) -> list[NotificationDelivery]:
    """Deliver one automation event to every active channel, idempotently per channel.

    build_kwargs(channel) returns the _send_channel_delivery content kwargs
    (text/subject/blocks/html_body/whatsapp_variables) for that channel.
    """
    deliveries: list[NotificationDelivery] = []
    for channel in _active_channels_for_run(run):
        if not should_deliver_automation_event(event_type, channel.channel_type):
            continue
        delivery, created = _delivery_for_event(
            run=run,
            channel=channel,
            event_type=event_type,
            request_payload=request_payload,
        )
        if not created and delivery.status == NotificationDeliveryStatus.SENT:
            deliveries.append(delivery)
            continue
        deliveries.append(
            _send_channel_delivery(
                run=run,
                channel=channel,
                delivery=delivery,
                event_type=event_type,
                **build_kwargs(channel),
            )
        )
    return deliveries


def send_topic_selection(data: dict[str, Any]) -> list[NotificationDelivery]:
    run = resolve_automation_run(data.get("notification_context"))
    if not run:
        return []
    from .daily_research_policy import pause_if_unanswered
    if pause_if_unanswered(run.automation.organization) or run.automation.status != ResearchAutomationStatus.ACTIVE:
        return []
    # A callback replay must not replace button indices or reset an approved run.
    if run.selected_topic or run.deliveries.filter(event_type="topic_selection", status="sent").exists():
        data = dict(run.callback_payload or data)
        if run.selected_topic:
            return []
    job_id = _callback_job_id(data)
    run.callback_payload = data
    if job_id and not run.content_factory_run_id:
        run.content_factory_run_id = job_id
    run.status = AutomationRunStatus.TOPIC_SELECTION_SENT
    run.last_error = ""
    run.save(update_fields=["callback_payload", "content_factory_run_id", "status", "last_error", "updated_at"])
    from .daily_research_policy import reset_empty_streak
    reset_empty_streak(run.automation.organization)

    # One digest for the whole fan-out: the analytics update leads the message
    # on every channel, then the research topics follow.
    digest = _article_performance_digest(run)
    return _fan_out_event(
        run=run,
        event_type="topic_selection",
        request_payload={"event_type": "topic_selection", "job_id": job_id, "options": _topic_options(data),
                         "daily_preference_ids": [key for key in (data.get("daily_research_selection") or {}).get("preference_ids", [])
                            if key in {p.get("id") for p in (run.request_payload or {}).get("daily_topic_policy", {}).get("preferences", [])}]},
        build_kwargs=lambda channel: {
            "text": _plain_topic_message(
                run,
                data,
                channel,
                confirmation_required=channel.channel_type == NotificationChannelType.EMAIL,
                digest=digest,
            ),
            "subject": f"Pick your next article for {run.automation.organization.domain}",
            "blocks": _topic_slack_blocks(run, data, channel, digest=digest),
            # Raw-HTML fallback used when no Customer.io template id is configured
            # (or when email goes via Resend).
            "html_body": (
                _topic_email_html(run, data, channel, digest=digest)
                if channel.channel_type == NotificationChannelType.EMAIL else None
            ),
            "whatsapp_variables": _whatsapp_topic_variables(run, data, digest=digest),
            "email_message_data": _topic_email_message_data(run, data, channel, digest=digest),
            "email_transactional_message_id": str(
                getattr(settings, "CUSTOMERIO_TOPIC_TEMPLATE_ID", "") or ""
            ).strip(),
        },
    )


def send_delivery_mode_required(data: dict[str, Any]) -> list[NotificationDelivery]:
    run = resolve_automation_run(data.get("notification_context"))
    if not run:
        return []
    if run.selected_delivery_mode and run.status == AutomationRunStatus.GENERATING:
        # A delivery mode was already selected (approval auto-resolves it), so
        # this prompt raced the selection and is stale — don't message anyone.
        return []
    job_id = _callback_job_id(data)
    # Only stamp when empty — a later revision/child callback resolving this
    # same run must not overwrite the article the automation owns.
    if job_id and not run.article_content_factory_run_id:
        run.article_content_factory_run_id = job_id
    run.callback_payload = data
    run.status = AutomationRunStatus.DELIVERY_MODE_REQUIRED
    run.save(update_fields=["article_content_factory_run_id", "callback_payload", "status", "updated_at"])

    text = _delivery_mode_text(run, data)
    subject = f"Choose article delivery mode for {run.automation.organization.domain}"
    return _fan_out_event(
        run=run,
        event_type="delivery_mode_required",
        request_payload={"event_type": "delivery_mode_required", "job_id": job_id},
        build_kwargs=lambda channel: {
            "text": text,
            "subject": subject,
            "html_body": (
                render_transactional_email(title=subject, paragraphs=(text,))
                if channel.channel_type == NotificationChannelType.EMAIL else None
            ),
        },
    )


def send_content_ready(data: dict[str, Any]) -> list[NotificationDelivery]:
    run = resolve_automation_run(data.get("notification_context"))
    if not run:
        return []
    job_id = _callback_job_id(data)
    # Only stamp when empty — a later revision/child callback resolving this
    # same run must not overwrite the article the automation owns.
    if job_id and not run.article_content_factory_run_id:
        run.article_content_factory_run_id = job_id
    run.callback_payload = data
    run.status = AutomationRunStatus.COMPLETED
    # Recovering a swept run to COMPLETED must not leave a stale timeout error.
    run.last_error = ""
    run.save(update_fields=["article_content_factory_run_id", "callback_payload", "status", "last_error", "updated_at"])

    message, links = _content_ready_message(run, data)
    text = "\n".join([message, *(f"{label}: {url}" for label, url in links)])
    email_links = [(label, url) for label, url in links if _email_link_url(url)]
    action_label, action_url = email_links[0] if email_links else ("", "")
    return _fan_out_event(
        run=run,
        event_type="content_ready",
        request_payload={"event_type": "content_ready", "job_id": job_id},
        build_kwargs=lambda channel: {
            "text": text,
            "subject": f"Article ready for {run.automation.organization.domain}",
            "html_body": render_transactional_email(
                title="Your article is ready",
                paragraphs=(message,),
                action_label=action_label,
                action_url=action_url,
                secondary_links=tuple(email_links[1:]),
            ) if channel.channel_type == NotificationChannelType.EMAIL else None,
        },
    )


def send_review_ready(data: dict[str, Any]) -> list[NotificationDelivery]:
    """Fan out the review link when a generated article awaits human review.

    Fires for article_review_ready and generation_pr_opened — the terminal
    reviewable outcomes of review_draft/publish_code deliveries, which
    otherwise notify nobody (content_ready only covers content_only runs).
    """
    job_id = _callback_job_id(data)
    run = resolve_automation_run_for_callback(data)
    if not run:
        # Not every review-ready callback belongs to an automation (web/Slack
        # runs have no channel to fan out to). Log so a genuinely dropped
        # notification — the failure mode this fallback exists to catch — is
        # diagnosable instead of silent.
        logger.info(
            "No automation run resolved for review-ready callback (job=%s); skipping channel fan-out.",
            job_id or "?",
        )
        return []
    # Only stamp the article run id when the run doesn't already have one: a
    # later revision/child callback can resolve this same run via its inherited
    # context, and must not overwrite the original article the automation owns.
    if job_id and not run.article_content_factory_run_id:
        run.article_content_factory_run_id = job_id
    run.callback_payload = data
    run.status = AutomationRunStatus.COMPLETED
    # Clear any stale timeout error: the job-id fallback can resolve a run the
    # sweep already flipped to FAILED, and recovering it to COMPLETED must not
    # leave content_factory_timeout on a run that actually finished.
    run.last_error = ""
    run.save(update_fields=["article_content_factory_run_id", "callback_payload", "status", "last_error", "updated_at"])

    return _fan_out_event(
        run=run,
        event_type="review_ready",
        request_payload={"event_type": "review_ready", "job_id": job_id},
        build_kwargs=lambda channel: {
            "text": _review_ready_text(run, data, channel),
            "subject": "Your article is ready to review",
            "blocks": _review_ready_slack_blocks(run, data, channel),
            "html_body": (
                _review_ready_email_html(run, data, channel)
                if channel.channel_type == NotificationChannelType.EMAIL else None
            ),
            "whatsapp_variables": _whatsapp_review_variables(run, data),
        },
    )


def research_empty_applies(run: Optional[AutomationRun], data: dict[str, Any]) -> bool:
    """Whether a ``research_empty`` callback may close this automation run (B23).

    Only a scheduled slot of the callback's own Content Factory run can be an
    empty night. A night that already delivered topics is not empty, whatever
    arrives late, and a callback for a different job never closes this slot.
    """
    if run is None or run.slot_index >= _manual_slot_base():
        return False
    job_id = _callback_job_id(data)
    if run.content_factory_run_id and job_id != run.content_factory_run_id:
        return False
    return not (run.selected_topic
                or run.deliveries.filter(event_type="topic_selection", status="sent").exists())


def send_research_empty(data: dict[str, Any]) -> list[NotificationDelivery]:
    """Record a scheduled night that found nothing new as a completed, empty run (B23).

    No failure, no staff alert. After ``EMPTY_NIGHTS_BEFORE_NOTICE`` empty
    nights in a row the founder gets one notice suggesting new seeds.
    """
    run = resolve_automation_run(data.get("notification_context"))
    if not research_empty_applies(run, data):
        return []
    job_id = _callback_job_id(data)
    run.callback_payload = data
    if job_id and not run.content_factory_run_id:
        run.content_factory_run_id = job_id
    run.status = AutomationRunStatus.COMPLETED
    run.last_error = ""
    run.save(update_fields=["callback_payload", "content_factory_run_id", "status", "last_error", "updated_at"])
    from .daily_research_policy import EMPTY_NIGHTS_BEFORE_NOTICE, record_empty_night
    if not record_empty_night(run):
        return []
    from founder_tools.my_startup.links import frontend_origin

    message = (
        f"Research for {run.automation.organization.domain} has found nothing new for "
        "a few nights. Add seed topics or competitors so it has fresh ground to cover"
    )
    url = f"{frontend_origin()}/my-startup/settings"
    return _fan_out_event(
        run=run,
        event_type="research_empty",
        request_payload={"event_type": "research_empty", "job_id": job_id,
                         "empty_nights": EMPTY_NIGHTS_BEFORE_NOTICE,
                         "empty_reason": str(data.get("empty_reason") or "")},
        build_kwargs=lambda channel: {
            "text": f"{message}: {url}",
            "subject": "Research needs new seed topics",
            "html_body": render_transactional_email(
                title="Research needs new seed topics",
                paragraphs=(f"{message}.",),
                action_label="Edit research settings",
                action_url=url,
            ) if channel.channel_type == NotificationChannelType.EMAIL else None,
        },
    )


def send_automation_paused_points(run: AutomationRun, *, required_points=None, current_balance=None) -> list[NotificationDelivery]:
    """The one notice for a points pause (B18), idempotent per run and channel."""
    from founder_tools.my_startup.links import frontend_origin

    numbers = ""
    if required_points and current_balance is not None and current_balance < required_points:
        numbers = (f" The next run uses {required_points} points and you have {current_balance}, "
                   f"so you need {required_points - current_balance} more.")
    message = (
        f"Daily research for {run.automation.organization.domain} is paused because there are not "
        f"enough points.{numbers} Get points and it starts again on its own"
    )
    url = f"{frontend_origin()}/my-startup/credits"
    return _fan_out_event(
        run=run,
        event_type="automation_paused_points",
        request_payload={"event_type": "automation_paused_points", "required_points": required_points,
                         "current_balance": current_balance},
        build_kwargs=lambda channel: {
            "text": f"{message}: {url}",
            "subject": "Daily research is paused",
            "html_body": render_transactional_email(
                title="Daily research is paused",
                paragraphs=(f"{message}.",),
                action_label="Get Roo points",
                action_url=url,
            ) if channel.channel_type == NotificationChannelType.EMAIL else None,
        },
    )


def _manual_slot_base() -> int:
    from .research_automations import MANUAL_SLOT_BASE
    return MANUAL_SLOT_BASE


def send_error(data: dict[str, Any]) -> list[NotificationDelivery]:
    run = resolve_automation_run_for_callback(data)
    if not run:
        return []
    # A delayed failure callback must not undo a completed draft or overwrite
    # its review link. Keep the run's normal completion notification idempotent.
    if run.status == AutomationRunStatus.COMPLETED:
        return []
    job_id = _callback_job_id(data)
    run.callback_payload = data
    run.status = AutomationRunStatus.FAILED
    run.last_error = str(data.get("error") or data.get("error_message") or "").strip()
    run.save(update_fields=["callback_payload", "status", "last_error", "updated_at"])
    if str(data.get("error_code") or "").strip().upper() == "INSUFFICIENT_ROO_POINTS":
        # B18: Content Factory refused the slot on points; pause rather than retry nightly.
        from .research_automations import pause_automation_for_points
        pause_automation_for_points(run, data)

    logger.warning("content_factory_failure_recorded_without_customer_notification automation_run=%s job=%s", run.id, job_id)
    return []


def approve_topic_for_run(
    run: AutomationRun,
    *,
    option_index: int,
    delivery_mode: Optional[str] = None,
) -> dict[str, Any]:
    data = dict(run.callback_payload or {})
    options = _topic_options(data)
    if option_index < 0 or option_index >= len(options):
        raise ValueError("Invalid topic option index.")
    option = options[option_index]
    keyword = _option_keyword(option)
    if not keyword:
        raise ValueError("Selected topic option is missing a keyword.")

    if run.article_content_factory_run_id:
        return {
            "status": run.status,
            "job_id": run.article_content_factory_run_id,
            "run_id": run.article_content_factory_run_id,
            "idempotent": True,
        }

    skip_alternatives = [
        _option_keyword(candidate)
        for index, candidate in enumerate(options)
        if index != option_index and _option_keyword(candidate)
    ]
    channel = run.automation.notification_channel
    source_job_id = run.content_factory_run_id or _callback_job_id(data)
    source_job = ContentFactoryJob.objects.filter(job_id=source_job_id).first()
    slack_user_id = (
        channel.route_id
        if channel.channel_type == NotificationChannelType.SLACK
        else (source_job.slack_user_id if source_job else "")
    )
    result = confirm_topic(
        domain=run.automation.organization.domain,
        confirmed_keyword=keyword,
        slack_user_id=slack_user_id or "",
        custom_title=option.get("suggested_title") or None,
        skip_alternatives=skip_alternatives,
        source_run_id=source_job_id,
        delivery_mode=delivery_mode,
        delivery_mode_confirmed=bool(delivery_mode),
        request_source=CONTENT_FACTORY_REQUEST_SOURCE,
        notification_context=notification_context_for_run(run),
    )
    child_job_id = str(result.get("job_id") or result.get("run_id") or "").strip()
    run.selected_topic = option
    if delivery_mode:
        run.selected_delivery_mode = delivery_mode
    if child_job_id:
        run.article_content_factory_run_id = child_job_id
    result_status = str(result.get("status") or "").strip()
    if result_status == "awaiting_delivery_mode" and not delivery_mode and child_job_id:
        # Don't bounce a second "choose delivery mode" prompt through the
        # channels: resolve the org default (review_draft unless configured)
        # and continue. On failure the existing prompt flow still applies.
        try:
            auto_result = set_article_delivery_mode(child_job_id)
        except Exception as exc:
            logger.warning("Auto delivery-mode selection failed for %s: %s", child_job_id, exc)
        else:
            resolved_mode = str(auto_result.get("delivery_mode") or "").strip()
            if resolved_mode:
                run.selected_delivery_mode = resolved_mode
            result_status = str(auto_result.get("status") or "").strip() or "queued"
            result = {**result, "status": result_status, "delivery_mode_autoselected": True}
    run.status = (
        AutomationRunStatus.DELIVERY_MODE_REQUIRED
        if result_status == "awaiting_delivery_mode"
        else AutomationRunStatus.GENERATING
    )
    run.save(
        update_fields=[
            "selected_topic",
            "selected_delivery_mode",
            "article_content_factory_run_id",
            "status",
            "updated_at",
        ]
    )
    from .daily_research_policy import record_engagement
    record_engagement(run.automation.organization, resume=True)
    return result


def set_delivery_mode_for_run(run: AutomationRun, *, delivery_mode: str) -> dict[str, Any]:
    job_id = run.article_content_factory_run_id or run.content_factory_run_id
    if not job_id:
        raise ValueError("No content-factory run is available for delivery-mode selection.")
    result = set_article_delivery_mode(job_id, delivery_mode)
    run.selected_delivery_mode = delivery_mode
    run.status = AutomationRunStatus.GENERATING
    run.save(update_fields=["selected_delivery_mode", "status", "updated_at"])
    return result


def pause_automations_if_no_active_channels(organization) -> bool:
    """Pause the org's active automations when no consented channel remains."""
    from content_factory.models import OrganizationContentConfig

    has_active = NotificationChannel.objects.filter(
        organization=organization,
        consent_state=NotificationConsentState.ACTIVE,
    ).exists()
    if has_active:
        return False
    paused = ResearchAutomation.objects.filter(
        organization=organization,
        status=ResearchAutomationStatus.ACTIVE,
    ).update(status=ResearchAutomationStatus.PAUSED)
    if paused:
        # Pausing the automation reopens the legacy daily-discovery gate, so
        # the legacy boolean must flip too or Slack sends would resume. Orgs
        # that never had an active automation keep their legacy setting.
        config = OrganizationContentConfig.objects.filter(organization=organization).first()
        if config and config.daily_discovery_enabled:
            config.daily_discovery_enabled = False
            config.save(update_fields=["daily_discovery_enabled", "updated_at"])
    return bool(paused)


def unsubscribe_channel_for_run(run: AutomationRun, *, channel_id: Optional[str] = None) -> dict[str, Any]:
    channel = None
    if channel_id:
        channel = NotificationChannel.objects.filter(
            id=channel_id,
            organization_id=run.automation.organization_id,
        ).first()
    if channel is None:
        # Legacy tokens carry no channel_id; they predate fan-out and always
        # targeted the automation's primary channel.
        channel = run.automation.notification_channel
    channel.consent_state = NotificationConsentState.OPTED_OUT
    channel.opted_out_at = timezone.now()
    channel.save(update_fields=["consent_state", "opted_out_at", "updated_at"])
    automation_paused = pause_automations_if_no_active_channels(run.automation.organization)
    return {
        "status": "unsubscribed",
        "channel_id": str(channel.id),
        "automation_id": str(run.automation_id),
        "automation_paused": automation_paused,
    }


def _resolve_automation_action_token(token: str) -> tuple[dict[str, Any], AutomationRun]:
    max_age = int(getattr(settings, "CONTENT_AUTOMATION_ACTION_MAX_AGE_SECONDS", DEFAULT_ACTION_MAX_AGE_SECONDS))
    payload = signing.loads(token, salt=AUTOMATION_ACTION_SALT, max_age=max_age)
    if payload.get("confirmation_required"):
        email_max_age = int(
            getattr(
                settings,
                "CONTENT_AUTOMATION_EMAIL_ACTION_MAX_AGE_SECONDS",
                DEFAULT_EMAIL_ACTION_MAX_AGE_SECONDS,
            )
        )
        # Re-validate the same timestamped signature with the shorter lifetime
        # used by daily email CTAs. Other channel actions keep the legacy TTL.
        payload = signing.loads(token, salt=AUTOMATION_ACTION_SALT, max_age=email_max_age)
    run = (
        AutomationRun.objects.select_related(
            "automation",
            "automation__organization",
            "automation__notification_channel",
        )
        .get(id=payload["automation_run_id"])
    )
    return payload, run


def preview_automation_action_token(token: str) -> dict[str, Any]:
    """Read-only details for the email confirmation landing page."""

    payload, run = _resolve_automation_action_token(token)
    action = str(payload.get("action") or "").strip()
    preview: dict[str, Any] = {
        "action": action,
        "confirmation_required": bool(payload.get("confirmation_required")),
        "automation_run_id": str(run.id),
        "domain": run.automation.organization.domain,
        "already_started": bool(run.article_content_factory_run_id),
        "article_run_id": str(run.article_content_factory_run_id or ""),
    }
    if action == "approve_topic":
        options = _topic_options(dict(run.callback_payload or {}))
        option_index = int(payload.get("option_index") or 0)
        if option_index < 0 or option_index >= len(options):
            raise ValueError("Invalid topic option index.")
        option = options[option_index]
        preview.update(
            {
                "option_index": option_index,
                "topic_title": _option_title(option),
                "keyword": _option_keyword(option),
            }
        )
    elif action == "unsubscribe":
        channel_id = str(payload.get("channel_id") or "").strip()
        channel = None
        if channel_id:
            channel = NotificationChannel.objects.filter(
                id=channel_id,
                organization_id=run.automation.organization_id,
            ).first()
        preview["channel_type"] = str(
            getattr(channel, "channel_type", "")
            or run.automation.notification_channel.channel_type
        )
    return preview


def handle_automation_action_token(token: str) -> dict[str, Any]:
    payload, run = _resolve_automation_action_token(token)
    action = str(payload.get("action") or "").strip()
    if action == "approve_topic":
        return approve_topic_for_run(
            run,
            option_index=int(payload.get("option_index") or 0),
            delivery_mode=payload.get("delivery_mode"),
        )
    if action == "delivery_mode":
        return set_delivery_mode_for_run(run, delivery_mode=str(payload.get("delivery_mode") or ""))
    if action == "unsubscribe":
        return unsubscribe_channel_for_run(run, channel_id=payload.get("channel_id"))
    raise ValueError(f"Unsupported automation action: {action}")


def verify_whatsapp_webhook_signature(*, url: str, params: dict[str, Any], signature: str) -> bool:
    """Validate Twilio's X-Twilio-Signature.

    Twilio signs the full public webhook URL with every POST param appended as
    key+value in key-sorted order, HMAC-SHA1 keyed by the auth token, base64.
    An unset auth token accepts everything (local/dev parity with sends).
    """
    auth_token = str(getattr(settings, "TWILIO_AUTH_TOKEN", "") or "").strip()
    if not auth_token:
        return True
    signed = str(url or "") + "".join(key + str(params[key]) for key in sorted(params.keys()))
    digest = hmac.new(auth_token.encode(), signed.encode(), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, str(signature or "").strip())


WHATSAPP_OPT_OUT_KEYWORDS = {"STOP", "UNSUBSCRIBE", "PAUSE"}
WHATSAPP_TOPIC_REPLY_WINDOW = timedelta(hours=48)


def _whatsapp_channels_for_sender(sender: str) -> list[NotificationChannel]:
    candidates = {sender, f"+{sender.lstrip('+')}"}
    return list(
        NotificationChannel.objects.filter(
            channel_type=NotificationChannelType.WHATSAPP,
            route_id__in=candidates,
        ).select_related("organization")
    )


def _handle_whatsapp_inbound_message(message: dict[str, Any]) -> dict[str, int]:
    sender = str(message.get("from") or "").strip()
    text = ""
    if isinstance(message.get("text"), dict):
        text = str(message["text"].get("body") or "").strip()
    if not sender or not text:
        return {}

    if text.upper() in WHATSAPP_OPT_OUT_KEYWORDS:
        opted_out = 0
        for channel in _whatsapp_channels_for_sender(sender):
            if channel.consent_state == NotificationConsentState.OPTED_OUT:
                continue
            channel.consent_state = NotificationConsentState.OPTED_OUT
            channel.opted_out_at = timezone.now()
            channel.save(update_fields=["consent_state", "opted_out_at", "updated_at"])
            pause_automations_if_no_active_channels(channel.organization)
            opted_out += 1
        return {"opted_out": opted_out}

    active_channels = [
        channel
        for channel in _whatsapp_channels_for_sender(sender)
        if channel.consent_state == NotificationConsentState.ACTIVE
    ]
    if not active_channels:
        # Unknown senders get no reply: auto-responding would be a spam vector.
        return {}

    if len({channel.organization_id for channel in active_channels}) == 1:
        from .daily_research_policy import record_engagement
        record_engagement(active_channels[0].organization, resume=True)

    if not re.fullmatch(r"[1-4]", text):
        send_whatsapp_text(sender, "Reply 1-3 to pick a topic when one is pending, or STOP to opt out.")
        return {"replied": 1}

    option_index = int(text) - 1
    org_ids = {channel.organization_id for channel in active_channels}
    pending_runs = list(
        AutomationRun.objects.filter(
            automation__organization_id__in=org_ids,
            status=AutomationRunStatus.TOPIC_SELECTION_SENT,
            scheduled_for_at__gte=timezone.now() - WHATSAPP_TOPIC_REPLY_WINDOW,
        )
        .select_related("automation", "automation__organization", "automation__notification_channel")
        .order_by("-scheduled_for_at")
    )
    if not pending_runs:
        send_whatsapp_text(
            sender,
            "There's no topic selection waiting right now. You'll get the next one at your scheduled time.",
        )
        return {"replied": 1}
    if len({run.automation.organization_id for run in pending_runs}) > 1:
        send_whatsapp_text(
            sender,
            "You have pending topics for more than one site. Please use the approval links in the message instead.",
        )
        return {"replied": 1}

    run = pending_runs[0]
    try:
        approve_topic_for_run(run, option_index=option_index)
    except ValueError as exc:
        send_whatsapp_text(sender, f"Couldn't approve option {text}: {exc}")
        return {"replied": 1}
    option = _topic_options(dict(run.callback_payload or {}))[option_index]
    send_whatsapp_text(
        sender,
        f'Locked in: "{_option_title(option)}". We\'ll start writing and message you when it\'s ready.',
    )
    return {"approved": 1, "replied": 1}


def handle_whatsapp_webhook(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle one Twilio inbound-message POST (flat form fields, one message).

    Delivery receipts go to a separately configured status-callback URL, so only
    user messages arrive here. A bad message must never fail the webhook —
    Twilio retries on non-2xx and would replay opt-outs/approvals.
    """
    sender = str(payload.get("WaId") or "").strip()
    if not sender:
        sender = str(payload.get("From") or "").strip().removeprefix("whatsapp:").lstrip("+")
    # Quick-reply button taps deliver the visible title as Body and the
    # developer-defined id as ButtonPayload; the topic template sets ids
    # "1"-"3", so prefer the payload and fall back to typed text.
    body = str(payload.get("ButtonPayload") or "").strip() or str(payload.get("Body") or "")
    message = {"from": sender, "text": {"body": body}}
    try:
        result = _handle_whatsapp_inbound_message(message)
    except Exception as exc:
        logger.warning("Failed handling WhatsApp inbound message: %s", exc)
        result = {}
    # The crm contacts store shares this number: honour STOP / START / JOIN
    # and keep replies to blasts. It must never change the result above.
    try:
        from crm.inbound import handle_inbound

        handle_inbound(
            channel="whatsapp",
            from_address=str(payload.get("From") or "").strip() or sender,
            body=str(payload.get("Body") or "") or str(payload.get("ButtonPayload") or ""),
            provider_id=str(payload.get("MessageSid") or "").strip(),
        )
    except Exception as exc:
        logger.warning("crm could not handle a WhatsApp inbound message: %s", exc.__class__.__name__)
    return {
        "status": "received",
        "opted_out": result.get("opted_out", 0),
        "approved": result.get("approved", 0),
        "replied": result.get("replied", 0),
    }
