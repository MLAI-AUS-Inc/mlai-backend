"""One message with article ideas, rendered for email, Slack, WhatsApp and MLAI Chat.

Every channel that asks a founder to pick an idea uses this module, so each
idea shows the same facts as its poster on the page: title, searches a month,
how they moved and how much competition there is, with one pick link per idea.
The words are those of ``topic_metrics``: no score, tier or share of 100.

Inputs are either content-factory topic options (snake_case, daily research)
or founder API topic candidates (camelCase, My startup). Both go through
``topic_metric_payload`` so a trend and its chart always share one source,
and a missing observation is never shown as a measured zero.
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlparse

from django.utils.safestring import mark_safe

from .topic_metrics import competition_words, finite_number, growth_words, topic_metric_payload, value_for

TOPIC_LIMIT = 3
COLOURS = {"up": "#1f7a4d", "level": "#5e566d", "down": "#b3261e"}
SOURCE_LABELS = {
    "dataforseo_labs": "Google searches",
    "dataforseo_bulk": "Google searches",
    "google_trends": "Google Trends",
    "glimpse": "Google Trends",
    "dataforseo_ai": "AI assistant searches",
}
CHOICE_LINE = "Nothing is written until you pick one."


@dataclass(frozen=True)
class TopicCard:
    rank: int
    title: str
    keyword: str
    pick_url: str
    volume_label: str = ""          # "480 searches a month"
    growth: str = ""                # "Doubled in six months"
    direction: str = ""             # up, level or down
    competition: str = ""           # "Some competition"
    trend_period: str = ""
    trend_source: str = ""
    history: tuple[float, ...] = ()
    history_labels: tuple[str, ...] = ()
    chart_url: str = ""
    chart_alt: str = ""

    @property
    def facts(self) -> list[str]:
        return [fact for fact in (self.volume_label, self.growth, self.competition) if fact]


def _text(value, limit=300) -> str:
    return " ".join(str(value or "").split())[:limit]


def _https(value) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 4096:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return raw


def _searches(topic) -> str:
    """'480 searches a month', or '' when nobody reported a number."""
    shown = _text(value_for(topic, "volume_display", "volumeDisplay", default=""), 40).removesuffix("searches/mo").strip()
    if value_for(topic, "volume_status", "volumeStatus") == "unavailable" or shown and not shown[0].isdigit():
        return ""
    number = finite_number(value_for(topic, "volume", "search_volume", "searchVolume"))
    if number is None:
        return f"{shown} searches a month" if shown else ""
    return f"{number:,.0f} search{'' if round(number) == 1 else 'es'} a month" if number >= 1 else ""


def _history(metrics) -> tuple[tuple[float, ...], tuple[str, ...]]:
    values, labels = [], []
    for row in metrics.get("monthlySearches") or []:
        number = finite_number(value_for(row, "search_volume", "volume"))
        if number is None:
            continue
        values.append(number)
        if row.get("year") is not None and row.get("month") is not None:
            labels.append(f"{date(int(row['year']), int(row['month']), 1):%b}")
        else:
            labels.append(str(row.get("date") or "")[5:10])
    return tuple(values), tuple(labels)


def card_from_topic(topic: dict, *, rank: int, pick_url: str) -> TopicCard:
    """Normalise one content-factory option or founder API candidate."""
    topic = topic if isinstance(topic, dict) else {}
    metrics = topic_metric_payload(topic)
    keyword = _text(value_for(topic, "keyword", "selected_keyword", "target_keyword", "targetKeyword", default=""), 160)
    title = _text(value_for(topic, "display_title", "displayTitle", "suggested_title", "suggestedTitle", "title",
                            default="") or keyword or "Untitled idea", 180)
    history, labels = _history(metrics)
    growth, competition = growth_words(metrics) or {}, competition_words(metrics.get("difficulty")) or {}
    source_label = _text(value_for(topic, "trend_source_label", "trendSourceLabel", default="")
                         or SOURCE_LABELS.get(str(metrics.get("trendSource") or ""), ""), 60)
    return TopicCard(
        rank=rank,
        title=title,
        keyword=keyword if keyword.lower() != title.lower() else "",
        pick_url=pick_url,
        volume_label=_searches(topic),
        growth=growth.get("text", ""),
        direction=growth.get("direction", ""),
        competition=competition.get("text", ""),
        trend_period=_text(metrics.get("trendPeriodLabel") or value_for(topic, "trend_period_label", default=""), 40),
        trend_source=source_label,
        history=history,
        history_labels=labels,
        chart_url=_https(value_for(topic, "chart_url", "chartUrl", default="")),
        chart_alt=_text(value_for(topic, "chart_alt", "chartAlt", default=""), 200),
    )


def cards_from_topics(topics, pick_url_for) -> list[TopicCard]:
    """Build up to three cards; ``pick_url_for(index, topic)`` returns each pick link."""
    cards = []
    for index, topic in enumerate([item for item in (topics or []) if isinstance(item, dict)][:TOPIC_LIMIT]):
        cards.append(card_from_topic(topic, rank=index + 1, pick_url=str(pick_url_for(index, topic) or "")))
    return cards


# ---------------------------------------------------------------- plain text

def _fact_line(card: TopicCard, *, pick: bool) -> str:
    return " ".join(f"{fact}." for fact in (["Roo’s pick"] if pick else []) + card.facts)


def render_text(cards, *, intro: str, markdown: bool = False, footer: str = "") -> str:
    """WhatsApp (plain) or MLAI Chat (markdown) body. Links stay on their own line."""
    lines = [intro, ""]
    for card in cards:
        head = f"{card.rank}. {card.title}"
        lines.append(f"**{head}**" if markdown else head)
        if facts := _fact_line(card, pick=card.rank == 1 and len(cards) > 1):
            lines.append(facts)
        if card.pick_url:
            lines.append(f"[Write this one]({card.pick_url})" if markdown else f"Write this one: {card.pick_url}")
        lines.append("")
    lines.append(CHOICE_LINE)
    if footer:
        lines.extend(["", footer])
    return "\n".join(lines).strip()


# --------------------------------------------------------------------- Slack

def render_slack_blocks(cards, *, intro: str, header: str) -> list[dict]:
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": header[:150], "emoji": True}},
        {"type": "section", "text": {"type": "mrkdwn", "text": intro[:3000]}},
    ]
    for card in cards:
        blocks.append({"type": "divider"})
        lines = [f"*{card.rank}. {card.title}*"]
        if facts := _fact_line(card, pick=card.rank == 1 and len(cards) > 1):
            lines.append(facts)
        section = {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)[:3000]}}
        if card.pick_url:
            section["accessory"] = {
                "type": "button",
                "text": {"type": "plain_text", "text": "Write this one", "emoji": True},
                "url": card.pick_url,
                "action_id": f"topic_choice_pick_{card.rank - 1}",
                **({"style": "primary"} if card.rank == 1 else {}),
            }
        blocks.append(section)
        if card.chart_url:
            blocks.append({"type": "image", "image_url": card.chart_url,
                           "alt_text": (card.chart_alt or f"Searches for {card.title}")[:2000]})
        source = ", ".join(part for part in (card.trend_source, card.trend_period) if part)
        if source:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": source}]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": CHOICE_LINE}]})
    return blocks


# --------------------------------------------------------------------- email

def _email_bars(card: TopicCard) -> str:
    """An email-safe bar chart built from table cells (no hosted image needed)."""
    if len(card.history) < 2:
        return ""
    top = max(card.history) or 1
    colour = COLOURS.get(card.direction, "#4f3a75")
    cells, labels = [], []
    last = len(card.history) - 1
    for index, value in enumerate(card.history):
        height = max(3, int(round(value / top * 44)))
        fill = colour if index == last else "#d9d0e8"
        cells.append(
            f'<td valign="bottom" align="center" style="padding:0 3px;height:48px;">'
            f'<div style="width:22px;height:{height}px;line-height:{height}px;font-size:1px;background:{fill};'
            f'border-radius:3px 3px 0 0;">&nbsp;</div></td>')
        label = card.history_labels[index] if index < len(card.history_labels) else ""
        labels.append(f'<td align="center" style="padding:3px 3px 0;font-size:11px;line-height:14px;color:#8a8199;">'
                      f'{html.escape(label)}</td>')
    return ('<table role="presentation" cellpadding="0" cellspacing="0" style="margin:4px 0 0;">'
            f'<tr>{"".join(cells)}</tr><tr>{"".join(labels)}</tr></table>')


def _email_chip(text: str, colour: str) -> str:
    return (f'<span style="display:inline-block;margin:0 6px 6px 0;padding:3px 9px;border-radius:999px;'
            f'background:#f3eff9;color:{colour};font-size:13px;line-height:18px;font-weight:600;">{html.escape(text)}</span>')


def render_email_html(cards, *, intro: str) -> str:
    """Cards for ``render_transactional_email(content_html=...)``."""
    parts = [f'<p style="margin:0 0 20px;">{html.escape(intro)}</p>']
    for card in cards:
        chips = [_email_chip(text, colour) for text, colour in (
            (card.volume_label, "#4f3a75"), (card.growth, COLOURS.get(card.direction, "#5e566d")),
            (card.competition, "#4f3a75")) if text]
        badge = ('<span style="display:inline-block;margin:0 0 8px;padding:2px 8px;border-radius:6px;background:#2fd8bf;'
                 'color:#12322d;font-size:12px;font-weight:700;">Roo’s pick</span><br>'
                 if card.rank == 1 and len(cards) > 1 else "")
        if card.chart_url:
            chart = (f'<img src="{html.escape(card.chart_url)}" alt="{html.escape(card.chart_alt or "Searches for " + card.title)}" '
                     'width="480" style="display:block;width:100%;max-width:480px;height:auto;margin:8px 0 0;border:0;">')
        else:
            chart = _email_bars(card)
        source = ", ".join(part for part in (card.trend_source, card.trend_period) if part)
        button = ""
        if card.pick_url:
            button = ('<table role="presentation" cellpadding="0" cellspacing="0" style="margin:14px 0 0;"><tr>'
                      '<td bgcolor="#4f3a75" style="background:#4f3a75;border-radius:8px;">'
                      f'<a href="{html.escape(card.pick_url)}" style="display:inline-block;padding:11px 20px;color:#ffffff;'
                      'text-decoration:none;font-size:15px;line-height:20px;font-weight:700;">Write this one</a></td></tr></table>')
        parts.append(
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="width:100%;margin:0 0 16px;border:1px solid #e6def0;border-radius:12px;">'
            '<tr><td style="padding:16px 18px;">'
            f'{badge}'
            f'<h2 style="margin:0 0 6px;font-size:19px;line-height:1.35;color:#241d33;">{html.escape(card.title)}</h2>'
            + (f'<p style="margin:0 0 10px;font-size:14px;color:#5e566d;">People search: '
               f'<strong>{html.escape(card.keyword)}</strong></p>' if card.keyword else "")
            + (f'<div style="margin:0 0 4px;">{"".join(chips)}</div>' if chips else "")
            + chart
            + (f'<p style="margin:4px 0 0;font-size:12px;color:#8a8199;">{html.escape(source)}</p>' if source else "")
            + button
            + '</td></tr></table>')
    parts.append(f'<p style="margin:4px 0 0;font-size:14px;color:#5e566d;">{CHOICE_LINE}</p>')
    return mark_safe("".join(parts))
