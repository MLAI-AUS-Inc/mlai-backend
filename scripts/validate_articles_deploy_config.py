#!/usr/bin/env python3
"""Validate the Articles and My startup switches before production mutation.

Every setting is optional: an empty value keeps whatever the host's ``.env``
already holds, so a release never switches a founder path off by omission.
mlai/settings.py turns most of these into ints at import, so a malformed value
would stop the web and worker containers from starting.
"""

from __future__ import annotations

from datetime import date, datetime
import json
import os
import re
import sys


FLAG_KEYS = (
    "ARTICLES_FREE_SETUP_RESEARCH_ENABLED",
    "ARTICLES_FREE_FIRST_ARTICLE_ENABLED",
    "ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED",
    "CONTENT_FACTORY_READ_ONLY",
    # A run keeps its own copy of its job's fields.
    "ARTICLES_RUN_JOB_DUAL_WRITE_ENABLED",
    # Joining, signing in and starting out in My startup.
    "COMMUNITY_CHAT_ONE_STEP_JOIN_ENABLED",
    "COMMUNITY_CHAT_INVITE_TOKENS_ENABLED",
    "MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED",
    "COMMUNITY_CHAT_REVIEW_CLEARED_EMAIL_ENABLED",
    "COMMUNITY_CHAT_DEVICE_AUTH_V2_ENABLED",
    "MY_STARTUP_ONE_FIELD_START_ENABLED",
    "MY_STARTUP_INTAKE_ENABLED",
    "MY_STARTUP_INTAKE_LOOKUP_ENABLED",
    "MY_STARTUP_WEBSITE_RESEARCH_ENABLED",
    "MY_STARTUP_ARTICLE_BRIEFS_ENABLED",
    "MY_STARTUP_ARTICLE_ONLY_READER_ENABLED",
    "MY_STARTUP_REVIEWED_ORDERS_ENABLED",
    "WEBSITE_GITHUB_CONNECTION_V1",
    "MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED",
    "MY_STARTUP_ONBOARDING_V3_ENABLED",
    "ARTICLES_DIRECTORY_V1_ENABLED",
    "ARTICLES_DIRECTORY_EMPTY_ENABLED",
    "ARTICLES_DIRECTORY_WRITES_PAUSED",
    "ARTICLES_FIRST_ARTICLE_CARD_ENABLED",
    # The whole staff console (its two actions, retry_now and
    # resolve_and_notify, and its routes), plus the acknowledgement due times of
    # existing founder journey alerts (founder_journey_alerts._ack_due_applies).
    # Empty keeps the host value; only an explicit operator true/false installs.
    "MY_STARTUP_STAFF_CONSOLE_ENABLED",
    # Every other founder Articles, My startup and Content Factory switch, so a
    # release can set any of them and none can only be changed by hand on the
    # host. Empty keeps the host value; no default changes. The three stuck-founder
    # alert switches, ARTICLES_GITHUB_OWNER_APPROVAL_PICKUP_ENABLED,
    # ARTICLES_SELF_HEAL_CLASS_BEFORE_WALL_ENABLED,
    # ARTICLES_SELF_HEAL_PRESERVE_CODE_ENABLED, ARTICLES_NO_GENERIC_STOP_ENABLED
    # and CONTENT_FACTORY_EDITORIAL_SUPERSEDED_OK are on by default.
    "ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED",
    "ARTICLES_FOUNDER_ALERT_THREADS_ENABLED",
    "ARTICLES_FOUNDER_ALERT_SUMMARY_ENABLED",
    "ARTICLES_GITHUB_OWNER_APPROVAL_PICKUP_ENABLED",
    "ARTICLES_STAFF_ALERT_RULES_ENABLED",
    "ARTICLES_STAFF_ESCALATION_LADDER_ENABLED",
    "ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE",
    "ARTICLES_REQUIRE_CONNECTED_WEBSITE",
    "ARTICLES_FAILURE_POLICY_V2_ENABLED",
    "ARTICLES_SELF_HEAL_POLICY_ENABLED",
    "ARTICLES_SELF_HEAL_CLASS_BEFORE_WALL_ENABLED",
    "ARTICLES_SELF_HEAL_PRESERVE_CODE_ENABLED",
    "ARTICLES_DISPATCH_RELIABILITY_ENABLED",
    "ARTICLES_NO_GENERIC_STOP_ENABLED",
    "ARTICLES_FOUNDER_HEALTH_REPORT_ENABLED",
    "MY_STARTUP_WEBSITE_PREFLIGHT_ENABLED",
    "CONTENT_FACTORY_EDITORIAL_SUPERSEDED_OK",
    "MY_STARTUP_IDEMPOTENT_PROFILE_SAVE_ENABLED",
    "MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED",
    "MY_STARTUP_TURN_REMINDERS_ENABLED",
    "MY_STARTUP_TEAM_ENABLED",
    "MY_STARTUP_EMAIL_INVITES_ENABLED",
    "MY_STARTUP_TEAM_DOMAIN_AUTO_JOIN_ENABLED",
    "MY_STARTUP_ARTICLE_IMPROVEMENTS_ENABLED",
    "MY_STARTUP_DELIVERY_LINKS_ENABLED",
    "ARTICLES_VOICE_RESHAPE_ENABLED",
)
# 0 means "no cap", "off" or, for the queue slots, "no ETA".
COUNT_KEYS = (
    "ARTICLES_FREE_SETUP_AUTOFILL_DAILY_CAP",
    "ARTICLES_FREE_SETUP_BASELINE_DAILY_CAP",
    "ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP",
    "ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD",
    "CONTENT_FACTORY_INTERACTIVE_QUEUE_SLOTS",
)
# 0 is refused: the sweep reads it as 1, and a per-IP sign-in limit of 0 removes
# that ceiling altogether. Raise a limit for a large event instead.
POSITIVE_KEYS = (
    "ARTICLES_FOUNDER_JOURNEY_ALERTS_MAX_PER_TICK",
    "AUTH_THROTTLE_IP_CODE_REQUESTS_PER_HOUR",
    "AUTH_THROTTLE_IP_VERIFY_PER_10M",
    "AUTH_THROTTLE_IP_PASSWORD_PER_10M",
    "AUTH_THROTTLE_IP_BOOTSTRAP_AUTHENTICATED_PER_10M",
    "AUTH_THROTTLE_IP_DEVICE_AUTH_PER_10M",
    # Invite links and desktop sign-in requests must live at least an hour or a second.
    "COMMUNITY_CHAT_INVITE_TOKEN_DEFAULT_TTL_HOURS",
    "COMMUNITY_CHAT_INVITE_TOKEN_MAX_TTL_HOURS",
    "COMMUNITY_CHAT_DEVICE_AUTH_MAX_LIFETIME_SECONDS",
)
ALERTS_SINCE = "ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE"
WORKSHOP_WINDOWS = "ARTICLES_WORKSHOP_WINDOWS"
# Startups created at or after this time confirm their details (onboarding v3).
# The backend ignores a naive time, which would leave the launch silently
# switched off.
ONBOARDING_LAUNCHED_AT = "MY_STARTUP_ONBOARDING_V3_LAUNCHED_AT"
# A Django REST framework rate such as 30/minute. A malformed one breaks every
# invite resolve at request time.
INVITE_RESOLVE_RATE = "COMMUNITY_CHAT_INVITE_RESOLVE_RATE"
DISCOVERY_RECONCILIATION_SINCE = "CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE"
NIGHTLY_RECONCILIATION_SINCE = "CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE"
# What connecting websites and checking articles may cost in one day (website_adapter). With 0 both wait until it is raised.
ADAPTER_DAILY_USD = "WEBSITE_ADAPTER_DAILY_USD"
ARTICLE_ORGANIZATIONS = ("ARTICLES_DIRECTORY_ORGANIZATIONS", "ARTICLES_QUICK_ANSWERS_ORGANIZATIONS", "ARTICLES_COMPONENTS_ORGANIZATIONS",
                         "ARTICLES_OWN_PICTURES_ORGANIZATIONS")
ORGANIZATION_ID = re.compile(r"[1-9][0-9]{0,18}")
KEYS = (ADAPTER_DAILY_USD, *FLAG_KEYS, *COUNT_KEYS, *POSITIVE_KEYS, ALERTS_SINCE, WORKSHOP_WINDOWS,
        ONBOARDING_LAUNCHED_AT, INVITE_RESOLVE_RATE, DISCOVERY_RECONCILIATION_SINCE, NIGHTLY_RECONCILIATION_SINCE,
        *ARTICLE_ORGANIZATIONS)

MAX_WORKSHOP_WINDOWS = 50
# An explicit offset is required: the scheduler reads a naive time as UTC,
# which would put a Melbourne workshop eleven hours out.
WINDOW_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})")
# Only what a list of {"start", "end"} timestamps needs, so the line stays
# literal in the host's .env (no '#', '$', quotes or backslashes).
WINDOWS_CHARACTERS = re.compile(r'[\[\]{}",: 0-9TZ+\-adenrst]*')


def _window_time(value) -> datetime | None:
    if not isinstance(value, str) or not WINDOW_TIME.fullmatch(value):
        return None
    try:
        # datetime.fromisoformat accepts "Z" only from Python 3.11.
        return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None


def _validate_workshop_windows(key: str, value: str) -> None:
    if not WINDOWS_CHARACTERS.fullmatch(value):
        raise ValueError(f'{key} must be a JSON list of {{"start", "end"}} timestamps')
    try:
        windows = json.loads(value)
    except ValueError as exc:
        raise ValueError(f"{key} must be valid JSON") from exc
    if not isinstance(windows, list) or len(windows) > MAX_WORKSHOP_WINDOWS:
        raise ValueError(f"{key} must be a JSON list of at most {MAX_WORKSHOP_WINDOWS} windows")
    for index, window in enumerate(windows, start=1):
        if not isinstance(window, dict) or set(window) != {"start", "end"}:
            raise ValueError(f'{key} window {index} must have exactly "start" and "end"')
        start, end = _window_time(window["start"]), _window_time(window["end"])
        if start is None or end is None:
            raise ValueError(f"{key} window {index} needs ISO 8601 times with an explicit offset")
        if end <= start:
            raise ValueError(f"{key} window {index} must end after it starts")


def article_organization_ids(value: str) -> frozenset[str]:
    """Return canonical Organization BigAutoField keys. One bad item disables the entire list."""
    if not value or value == "disabled":
        return frozenset()
    ids = frozenset(item.strip(" ") for item in value.split(","))
    if any(not ORGANIZATION_ID.fullmatch(item) or int(item) > 2**63 - 1 for item in ids):
        return frozenset()
    return ids


def component_organizations(value: str) -> frozenset[str]:
    """Reserve one explicit mode for the full catalogue. Never widen an invalid list."""
    return frozenset({"automatic"}) if value == "automatic" else article_organization_ids(value)


def validate_single(key: str, value: str, *, optional: bool = False) -> None:
    """Reject malformed single-line configuration without echoing its value."""
    if optional and not value:
        return
    if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
        raise ValueError(f"{key} must be a non-empty single-line value")
    if key == ADAPTER_DAILY_USD:
        if not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,2})?", value):
            raise ValueError(f"{key} must be an amount of dollars, 0 or more")
    elif key in ARTICLE_ORGANIZATIONS:
        components = key in ("ARTICLES_COMPONENTS_ORGANIZATIONS", "ARTICLES_OWN_PICTURES_ORGANIZATIONS")
        parse = component_organizations if components else article_organization_ids
        if value != "disabled" and not parse(value):
            modes = "automatic or disabled" if components else "disabled"
            raise ValueError(f"{key} must contain comma-separated positive decimal organization IDs or {modes}")
    elif key in FLAG_KEYS:
        if value not in {"true", "false"}:
            raise ValueError(f"{key} must be true or false")
    elif key in COUNT_KEYS:
        if not re.fullmatch(r"0|[1-9][0-9]{0,8}", value):
            raise ValueError(f"{key} must be a whole number of 0 or more")
    elif key in POSITIVE_KEYS:
        if not re.fullmatch(r"[1-9][0-9]{0,8}", value):
            raise ValueError(f"{key} must be a whole number of 1 or more")
    elif key == ALERTS_SINCE:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError
            date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{key} must be an ISO date (YYYY-MM-DD)") from exc
    elif key == WORKSHOP_WINDOWS:
        _validate_workshop_windows(key, value)
    elif key == ONBOARDING_LAUNCHED_AT:
        if _window_time(value) is None:
            raise ValueError(f"{key} must be an ISO 8601 time with an explicit offset")
    elif key in {DISCOVERY_RECONCILIATION_SINCE, NIGHTLY_RECONCILIATION_SINCE}:
        if value != "disabled" and _window_time(value) is None:
            raise ValueError(f"{key} must be an ISO 8601 time with an explicit offset or disabled")
    elif key == INVITE_RESOLVE_RATE:
        if not re.fullmatch(r"[1-9][0-9]{0,6}/(?:s|sec|second|m|min|minute|h|hour|d|day)", value):
            raise ValueError(f"{key} must be a rate such as 30/minute")
    else:
        raise ValueError("Unsupported Articles configuration key")


def validate(environment: dict[str, str]) -> None:
    """Validate every Articles setting a release may carry; each may be left empty."""
    for key in KEYS:
        validate_single(key, environment.get(key, ""), optional=True)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--stdin":
            validate_single(sys.argv[2], sys.stdin.read())
        elif len(sys.argv) == 1:
            validate(dict(os.environ))
        else:
            raise ValueError("Use no arguments, or --stdin with a configuration key")
    except ValueError as error:
        raise SystemExit(str(error)) from error
