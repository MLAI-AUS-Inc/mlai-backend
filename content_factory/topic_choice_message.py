"""One topic-choice message, rendered for email, Slack, WhatsApp and MLAI Chat.

Every channel that asks a founder to pick an article topic uses this module,
so each topic shows the same facts: title, keyword, monthly searches, the
search trend (direction, change and a small chart), difficulty and why it is
recommended, with one pick link per topic.

Inputs are either content-factory topic options (snake_case, daily research)
or founder API topic candidates (camelCase, My startup). Both go through
``topic_metric_payload`` so a trend and its chart always share one source,
and a missing observation is never shown as a measured zero.
"""
from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urlparse

from django.utils.safestring import mark_safe

from .topic_metrics import finite_number, topic_metric_payload, value_for

TOPIC_LIMIT = 3
SPARK_BLOCKS = "▁▂▃▄▅▆▇█"
TREND_COPY = {
    "breakout": ("Breakout", "⇧", "#1f7a4d"),
    "rising": ("Rising", "↑", "#1f7a4d"),
    "stable": ("Steady", "→", "#5e566d"),
    "declining": ("Falling", "↓", "#b3261e"),
}
SOURCE_LABELS = {
    "dataforseo_labs": "Google searches",
    "dataforseo_bulk": "Google searches",
    "google_trends": "Google Trends",
    "glimpse": "Google Trends",
    "dataforseo_ai": "AI assistant searches",
}


@dataclass(frozen=True)
class TopicCard:
    rank: int
    title: str
    keyword: str
    pick_url: str
    volume_label: str = ""
    trend_status: str = "unknown"
    trend_percent: float | None = None
    trend_period: str = ""
    trend_source: str = ""
    history: tuple[float, ...] = ()
    history_labels: tuple[str, ...] = ()
    difficulty: int | None = None
    why: str = ""
    chart_url: str = ""
    chart_alt: str = ""
    recommended: bool = False
    extra: dict = field(default_factory=dict, compare=False)

    @property
    def trend_label(self) -> str:
        """'Rising +42% (Jun 2026 – Nov 2026)', or '' when no trend was measured."""
        copy = TREND_COPY.get(self.trend_status)
        if not copy:
            return ""
        label = f"{copy[0]} {copy[1]}"
        if self.trend_percent is not None and self.trend_status in {"rising", "declining"}:
            label += f" {self.trend_percent:+.0f}%"
        return label

    @property
    def difficulty_label(self) -> str:
        if self.difficulty is None:
            return ""
        word = "Easy" if self.difficulty < 30 else "Medium" if self.difficulty < 60 else "Hard"
        return f"{word} to rank ({self.difficulty}/100)"

    @property
    def sparkline(self) -> str:
        return sparkline(self.history)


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


def compact_number(value) -> str:
    number = finite_number(value)
    if number is None or number < 0:
        return ""
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(int(round(number)))


def sparkline(values) -> str:
    """Unicode bars that render the same in email, Slack, WhatsApp and Chat."""
    points = [value for value in (finite_number(item) for item in values or ()) if value is not None and value >= 0]
    if len(points) < 2:
        return ""
    low, top = min(points), max(points)
    if top - low < 0.2 * top:
        # Small swings stay small: scale from zero so steady demand looks steady.
        low = 0
    if top == low:
        return SPARK_BLOCKS[3] * len(points)
    steps = len(SPARK_BLOCKS) - 1
    return "".join(SPARK_BLOCKS[int((point - low) / (top - low) * steps + 0.5)] for point in points)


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
                            default="") or keyword or "Untitled topic", 180)
    volume = _text(value_for(topic, "volume_display", "volumeDisplay", default=""), 40)
    if not volume:
        volume = compact_number(value_for(topic, "volume", "search_volume", "searchVolume"))
    history, labels = _history(metrics)
    if not volume and history:
        volume = compact_number(history[-1])
    status = str(metrics.get("trendStatus") or "unknown")
    if status == "unknown":
        legacy = str(value_for(topic, "trending_status", "trend_status", "trend", default="") or "").lower()
        status = legacy if legacy in TREND_COPY else "unknown"
    percent = finite_number(metrics.get("trendPercent"))
    if percent is None:
        percent = finite_number(value_for(topic, "trend_percent", "trendPercent"))
    source = str(metrics.get("trendSource") or "")
    source_label = _text(value_for(topic, "trend_source_label", "trendSourceLabel", default="")
                         or SOURCE_LABELS.get(source, ""), 60)
    why = _text(value_for(topic, "why_recommended", "whyRecommended", "recommendation_reason", "recommendationReason",
                          "explanation", "reason", default=""), 280)
    return TopicCard(
        rank=rank,
        title=title,
        keyword=keyword if keyword.lower() != title.lower() else "",
        pick_url=pick_url,
        volume_label=f"{volume} searches a month" if volume else "",
        trend_status=status,
        trend_percent=percent,
        trend_period=_text(metrics.get("trendPeriodLabel") or value_for(topic, "trend_period_label", default=""), 40),
        trend_source=source_label,
        history=history,
        history_labels=labels,
        difficulty=metrics.get("difficulty"),
        why=why,
        chart_url=_https(value_for(topic, "chart_url", "chartUrl", default="")),
        chart_alt=_text(value_for(topic, "chart_alt", "chartAlt", default=""), 200),
        recommended=bool(topic.get("recommended")) or rank == 1,
    )


def cards_from_topics(topics, pick_url_for) -> list[TopicCard]:
    """Build up to three cards; ``pick_url_for(index, topic)`` returns each pick link."""
    cards = []
    for index, topic in enumerate([item for item in (topics or []) if isinstance(item, dict)][:TOPIC_LIMIT]):
        cards.append(card_from_topic(topic, rank=index + 1, pick_url=str(pick_url_for(index, topic) or "")))
    return cards


# ---------------------------------------------------------------- plain text

def _fact_line(card: TopicCard) -> str:
    facts = []
    if card.trend_label:
        facts.append(f"{card.sparkline} {card.trend_label}".strip())
    if card.volume_label:
        facts.append(card.volume_label)
    if card.difficulty_label:
        facts.append(card.difficulty_label)
    return " · ".join(facts)


def render_text(cards, *, intro: str, markdown: bool = False, footer: str = "") -> str:
    """WhatsApp (plain) or MLAI Chat (markdown) body. Links stay on their own line."""
    lines = [intro, ""]
    for card in cards:
        head = f"{card.rank}. {card.title}"
        lines.append(f"**{head}**" if markdown else head)
        if card.keyword:
            lines.append(f"Search: {card.keyword}")
        facts = _fact_line(card)
        if facts:
            lines.append(facts)
        if card.why:
            lines.append(f"_{card.why}_" if markdown else card.why)
        if card.pick_url:
            lines.append(f"[Write this one]({card.pick_url})" if markdown else f"Pick {card.rank}: {card.pick_url}")
        lines.append("")
    lines.append("We only start writing once you pick a topic.")
    if footer:
        lines.extend(["", footer])
    return "\n".join(lines).strip()


# --------------------------------------------------------------------- Slack

def render_slack_blocks(cards, *, intro: str, header: str = "Pick your next article") -> list[dict]:
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": header[:150], "emoji": True}},
        {"type": "section", "text": {"type": "mrkdwn", "text": intro[:3000]}},
    ]
    for card in cards:
        blocks.append({"type": "divider"})
        lines = [f"*{card.rank}. {card.title}*"]
        if card.keyword:
            lines.append(f"`{card.keyword}`")
        if card.why:
            lines.append(f"_{card.why}_")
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
        fields = []
        if card.trend_label:
            fields.append({"type": "mrkdwn", "text": f"*Trend*\n{card.sparkline} {card.trend_label}".strip()})
        if card.volume_label:
            fields.append({"type": "mrkdwn", "text": f"*Demand*\n{card.volume_label}"})
        if card.difficulty_label:
            fields.append({"type": "mrkdwn", "text": f"*Difficulty*\n{card.difficulty_label}"})
        if fields:
            blocks.append({"type": "section", "fields": fields})
        if card.chart_url:
            blocks.append({"type": "image", "image_url": card.chart_url,
                           "alt_text": (card.chart_alt or f"Search trend for {card.title}")[:2000]})
        source = " · ".join(part for part in (card.trend_source, card.trend_period) if part)
        if source:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": source}]})
    blocks.append({"type": "context", "elements": [
        {"type": "mrkdwn", "text": "We only start writing once you pick a topic."}]})
    return blocks


# --------------------------------------------------------------------- email

def _email_bars(card: TopicCard) -> str:
    """An email-safe bar chart built from table cells (no hosted image needed)."""
    if len(card.history) < 2:
        return ""
    top = max(card.history) or 1
    colour = TREND_COPY.get(card.trend_status, ("", "", "#4f3a75"))[2]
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
    """Topic cards for ``render_transactional_email(content_html=...)``."""
    parts = [f'<p style="margin:0 0 20px;">{html.escape(intro)}</p>']
    for card in cards:
        colour = TREND_COPY.get(card.trend_status, ("", "", "#5e566d"))[2]
        chips = []
        if card.trend_label:
            chips.append(_email_chip(card.trend_label, colour))
        if card.volume_label:
            chips.append(_email_chip(card.volume_label, "#4f3a75"))
        if card.difficulty_label:
            chips.append(_email_chip(card.difficulty_label, "#4f3a75"))
        badge = ('<span style="display:inline-block;margin:0 0 8px;padding:2px 8px;border-radius:6px;background:#2fd8bf;'
                 'color:#12322d;font-size:12px;font-weight:700;letter-spacing:0.02em;">OUR PICK</span><br>'
                 if card.recommended and card.rank == 1 else "")
        chart = ""
        if card.chart_url:
            chart = (f'<img src="{html.escape(card.chart_url)}" alt="{html.escape(card.chart_alt or "Search trend for " + card.title)}" '
                     'width="480" style="display:block;width:100%;max-width:480px;height:auto;margin:8px 0 0;border:0;">')
        else:
            chart = _email_bars(card)
        source = " · ".join(part for part in (card.trend_source, card.trend_period) if part)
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
            f'{badge}<p style="margin:0 0 4px;font-size:13px;color:#8a8199;font-weight:600;">Topic {card.rank}</p>'
            f'<h2 style="margin:0 0 6px;font-size:19px;line-height:1.35;color:#241d33;">{html.escape(card.title)}</h2>'
            + (f'<p style="margin:0 0 10px;font-size:14px;color:#5e566d;">People search: '
               f'<strong>{html.escape(card.keyword)}</strong></p>' if card.keyword else "")
            + (f'<div style="margin:0 0 4px;">{"".join(chips)}</div>' if chips else "")
            + chart
            + (f'<p style="margin:4px 0 0;font-size:12px;color:#8a8199;">{html.escape(source)}</p>' if source else "")
            + (f'<p style="margin:10px 0 0;">{html.escape(card.why)}</p>' if card.why else "")
            + button
            + '</td></tr></table>')
    parts.append('<p style="margin:4px 0 0;font-size:14px;color:#5e566d;">We only start writing once you pick a topic.</p>')
    return mark_safe("".join(parts))


# ---------------------------------------------------------------- draft ready

def article_screenshot_url(result) -> str:
    """First https screenshot of the generated article preview, if any."""
    result = result if isinstance(result, dict) else {}
    surfaces = (result, result.get("result") if isinstance(result.get("result"), dict) else {},
                result.get("latest_control_response") if isinstance(result.get("latest_control_response"), dict) else {})
    for surface in surfaces:
        for key in ("article_screenshot_url", "preview_screenshot_urls", "uploaded_screenshots"):
            value = surface.get(key)
            for item in (value if isinstance(value, list) else [value]):
                url = _https(item)
                if url:
                    return url
    return ""


def screenshot_email_html(url: str, *, title: str, link: str = "") -> str:
    url = _https(url)
    if not url:
        return ""
    image = (f'<img src="{html.escape(url)}" alt="{html.escape("Screenshot of " + (title or "your article"))}" width="536" '
             'style="display:block;width:100%;max-width:536px;height:auto;border:1px solid #e6def0;border-radius:10px;">')
    if link:
        image = f'<a href="{html.escape(link)}" style="text-decoration:none;">{image}</a>'
    return mark_safe(f'<div style="margin:4px 0 16px;">{image}</div>')
