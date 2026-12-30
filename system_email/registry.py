"""Every transactional message MLAI sends, keyed by a stable message key.

A message key names one email and its templates. The key is also what the
``SYSTEM_EMAIL_RESEND_MESSAGES`` switch lists, so it must never be renamed
once a deployment routes it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

AUTH = "auth"
NOTIFICATION = "notification"


@dataclass(frozen=True)
class MessageSpec:
    """How one message is rendered and classified.

    ``prerendered`` specs take subject/html/text from the caller, which already
    builds them in Python; the others render Django templates from context.
    ``unsubscribe`` specs are optional mail: they carry ``List-Unsubscribe``
    headers (the caller's one-click URL when it has one, plus the mailto).
    """

    key: str
    category: str
    subject: str = ""
    html_template: str = ""
    text_template: str = ""
    required_context: tuple[str, ...] = field(default_factory=tuple)
    prerendered: bool = False
    unsubscribe: bool = False


_SPECS = (
    MessageSpec(key="shop_receipt", category=NOTIFICATION, prerendered=True),
    MessageSpec(key="shop_pickup_ready", category=NOTIFICATION, prerendered=True),
    MessageSpec(
        key="chat_signup_face",
        category=AUTH,
        subject="Complete your human check to get your MLAI Chat code",
        html_template="system_email/chat_signup_face.html",
        text_template="system_email/chat_signup_face.txt",
        required_context=("check_url", "expires_minutes"),
    ),
    MessageSpec(
        key="chat_sign_in_code",
        category=AUTH,
        subject="Your MLAI Chat code: {{ verification_code }}",
        html_template="system_email/chat_sign_in_code.html",
        text_template="system_email/chat_sign_in_code.txt",
        required_context=("verification_code", "expires_minutes"),
    ),
    *(
        MessageSpec(
            key=f"chat_email_change_{kind}", category=AUTH, subject=subject,
            html_template="system_email/email_change.html",
            text_template="system_email/email_change.txt",
            required_context=("new_email_masked",),
        )
        for kind, subject in (
            ("current_code", "Confirm your MLAI sign-in email change"),
            ("new_code", "Verify your new MLAI sign-in email"),
            ("receipt", "Your MLAI sign-in email changed"),
        )
    ),
    MessageSpec(
        key="magic_link",
        category=AUTH,
        subject="Your sign-in link for {{ app_name }}",
        html_template="system_email/magic_link.html",
        text_template="system_email/magic_link.txt",
        required_context=("magic_link", "app_name"),
    ),
    MessageSpec(
        key="password_reset",
        category=AUTH,
        subject="Set or reset your MLAI password",
        html_template="system_email/password_reset.html",
        text_template="system_email/password_reset.txt",
        required_context=("reset_link",),
    ),
    MessageSpec(
        key="mentor_invite",
        category=NOTIFICATION,
        subject="{{ inviter_first_name|default:'MLAI' }} invited you to mentor at MLAI",
        html_template="system_email/mentor_invite.html",
        text_template="system_email/mentor_invite.txt",
        required_context=("accept_url", "explainer_url", "expires_on", "invited_email", "inviter_name", "asset_base"),
    ),
    MessageSpec(
        key="mentor_session_feedback",
        category=NOTIFICATION,
        subject="{% autoescape off %}How was your session with {{ mentor_first }}?{% endautoescape %}",
        html_template="system_email/mentor_session_feedback.html",
        text_template="system_email/mentor_session_feedback.txt",
        required_context=(
            "mentor_name", "mentor_first", "date_long", "time_range", "place",
            "url_sad", "url_neutral", "url_happy", "url_no_show", "unsubscribe_url", "asset_base",
        ),
        unsubscribe=True,
    ),
    MessageSpec(
        key="startup_team_invite",
        category=NOTIFICATION,
        subject="{% autoescape off %}{{ inviter_name }} invited you to join {{ startup_name }} on MLAI{% endautoescape %}",
        html_template="system_email/startup_team_invite_v1.html",
        text_template="system_email/startup_team_invite_v1.txt",
        required_context=("startup_name", "inviter_name", "invite_email", "expires_on", "accept_url", "asset_base"),
    ),
    MessageSpec(
        key="pulse_private_share",
        category=NOTIFICATION,
        subject=("{% autoescape off %}{% if update_title %}{{ inviter_name }} shared {{ startup_name }}’s "
                 "{{ update_title }} with you{% elif renewal %}Your new link to {{ startup_name }}’s updates"
                 "{% else %}{{ inviter_name }} shared {{ startup_name }}’s private updates with you"
                 "{% endif %}{% endautoescape %}"),
        html_template="system_email/pulse_private_share.html",
        text_template="system_email/pulse_private_share.txt",
        required_context=("startup_name", "inviter_name", "open_url", "stop_url", "asset_base"),
        unsubscribe=True,
    ),
    MessageSpec(
        key="arcade_codex_prize",
        category=NOTIFICATION,
        subject="You won $50 in Codex credits at MLAI Arcade",
        html_template="system_email/arcade_codex_prize.html",
        text_template="system_email/arcade_codex_prize.txt",
        required_context=("activation_code", "activation_url"),
    ),
    MessageSpec(
        key="event_perk_code",
        category=NOTIFICATION,
        subject="Your {{ perk_label|lower }} code for {{ event_name }}",
        html_template="system_email/event_perk_code.html",
        text_template="system_email/event_perk_code.txt",
        required_context=("coupon_code", "checkout_url", "event_name", "perk_label", "points_cost", "expires_display"),
    ),
    MessageSpec(key="notification_channel_verify", category=AUTH, prerendered=True),
    MessageSpec(key="article_review_ready", category=NOTIFICATION, prerendered=True, unsubscribe=True),
    MessageSpec(key="article_content_ready", category=NOTIFICATION, prerendered=True, unsubscribe=True),
    MessageSpec(key="article_report_ready", category=NOTIFICATION, prerendered=True, unsubscribe=True),
    MessageSpec(key="daily_research_topics", category=NOTIFICATION, prerendered=True, unsubscribe=True),
    MessageSpec(key="daily_research_empty", category=NOTIFICATION, prerendered=True, unsubscribe=True),
    MessageSpec(key="daily_research_paused_points", category=NOTIFICATION, prerendered=True, unsubscribe=True),
    # Plan E3b: "Tell me when this changes" on the not-on-GitHub exit.
    MessageSpec(key="founder_website_lead_reminder", category=NOTIFICATION, prerendered=True, unsubscribe=True),
    MessageSpec(
        key="startup_portfolio_pulse",
        category=NOTIFICATION,
        subject="Your {{ month }} Pulse update",
        html_template="system_email/startup_portfolio_pulse.html",
        text_template="system_email/startup_portfolio_pulse.txt",
        required_context=("month", "startups"),
        unsubscribe=True,
    ),
    MessageSpec(
        key="monthly_update_7d",
        category=NOTIFICATION,
        subject="A quick heads-up about your coworking discount",
        html_template="system_email/monthly_update_7d.html",
        text_template="system_email/monthly_update_7d.txt",
        required_context=("startups",),
        unsubscribe=True,
    ),
    MessageSpec(
        key="monthly_update_1d",
        category=NOTIFICATION,
        subject="Your coworking discount is due to renew",
        html_template="system_email/monthly_update_1d.html",
        text_template="system_email/monthly_update_1d.txt",
        required_context=("startups",),
        unsubscribe=True,
    ),
)

MESSAGES: dict[str, MessageSpec] = {spec.key: spec for spec in _SPECS}


class UnknownMessageError(KeyError):
    """Raised for a message key that is not registered."""


def get_spec(message_key: str) -> MessageSpec:
    """Return the spec for ``message_key`` or raise ``UnknownMessageError``."""
    try:
        return MESSAGES[message_key]
    except KeyError as exc:
        raise UnknownMessageError(message_key) from exc
