"""Pure, exact Volunteer action policy; no database or Django initialisation required.

The action catalogue, Roo amounts and calendar periods live here. Levels and
ranks are the 200-level ladder in ``ladder.py``. The retired seven-level
ladder and its wallet bonuses were removed in November 2026.
"""

from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from zoneinfo import ZoneInfo

from startup_updates.reward_policy import MONTHLY_POINTS, STANDARD_POINTS

# Label written into each recognition's ``policy_snapshot``; the action
# catalogue below still carries it. Levels are ``ladder.VERSION`` (v6).
ACTIONS_VERSION = "mlai-volunteer-v5"
MICROROO = 1_000_000
MELBOURNE = ZoneInfo("Australia/Melbourne")


def roo(value):
    """Serialize integer microroo as an exact decimal Roo string."""
    return (
        format(Decimal(value) / MICROROO, "f").rstrip("0").rstrip(".")
        if value % MICROROO
        else str(value // MICROROO)
    )


def microroo(value):
    """Parse nonnegative decimal Roo without rounding or binary floating point."""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError("invalid_reward")
    try:
        amount = Decimal(value)
        if (
            not amount.is_finite()
            or amount < 0
            or amount > Decimal("1000000000")
            or amount != amount.quantize(Decimal("0.000001"))
        ):
            raise ValueError("invalid_reward")
        return int(amount * MICROROO)
    except DecimalException as exc:
        raise ValueError("invalid_reward") from exc


def period_bounds(occurred_at, period):
    """Return timezone-aware Melbourne calendar boundaries using occurrence time."""
    if occurred_at.tzinfo is None:
        raise ValueError("timestamp_requires_timezone")
    local = occurred_at.astimezone(MELBOURNE)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        start -= timedelta(days=start.weekday())
        end = start + timedelta(days=7)
    elif period == "month":
        start = start.replace(day=1)
        end = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
    else:
        raise ValueError("invalid_period")
    return start, end


def startup_update_description(points=MONTHLY_POINTS):
    """Explain Pulse rewards on the member dashboard and volunteer catalogue."""
    return (
        "You can publish without an ABN. For points, verify your ABN and describe this month’s progress. "
        "The limit is one reward per ABN per Melbourne calendar month across all profiles. "
        f"The reward is {points} Roo points if you share publicly or with the MLAI committee and approved mentors "
        "and we verify your registration, name and website. "
        f"Otherwise it’s {STANDARD_POINTS} Roo points, including for private updates. "
        "Only shared updates unlock discounts for 30 days from first approval."
    )


def catalogue(monthly_reward=20):
    """Return current templates; configured monthly reward remains authoritative."""
    rows = (
        (
            "introduce_yourself",
            "Introduce yourself",
            "Share who you are and what you are building or learning.",
            4,
            4,
            False,
            "once",
            1,
            "intro",
            "post",
            "start_here",
        ),
        (
            "boost_startup",
            "Engage with a startup post",
            "React positively to another member's post in #boost-my-startup, or reply done after supporting it. Earn once per post.",
            2,
            2,
            False,
            "post",
            1,
            "boost",
            "reaction",
            "boost_startup",
        ),
        (
            "attend_first_event",
            "Attend your first MLAI event",
            "Meet the community at a verified event check-in.",
            2,
            2,
            False,
            "once",
            1,
            "attendance",
            "attendance",
            None,
        ),
        (
            "volunteer_event",
            "Volunteer at an MLAI event",
            "Help with setup, welcome, check-in, catering or pack-down; agree the scope with your guide.",
            6,
            18,
            True,
            "event",
            1,
            "event",
            "human",
            None,
        ),
        (
            "monthly_startup_update",
            "Share a monthly startup update",
            startup_update_description(),
            MONTHLY_POINTS,
            MONTHLY_POINTS,
            False,
            "month",
            1,
            "monthly_update",
            "monthly_update",
            "monthly_updates",
        ),
        (
            "monthly_learning_update",
            "Submit a monthly build/learning update",
            "Share an experiment, evidence, learning and next step.",
            monthly_reward,
            monthly_reward,
            False,
            "month",
            1,
            "monthly_update",
            "human",
            "monthly_updates",
        ),
        (
            "coworking_induction",
            "Complete coworking induction",
            "Meet the host and complete an induction.",
            6,
            6,
            False,
            "once",
            1,
            "induction",
            "human",
            None,
        ),
        (
            "share_first_meme",
            "Share a funny, appropriate meme",
            "Share something that makes the community smile.",
            1,
            1,
            False,
            "once",
            1,
            "meme",
            "human",
            "random",
        ),
        (
            "first_channel_contribution",
            "Make a useful channel post",
            "Share a useful resource, thoughtful question or relevant observation.",
            1,
            1,
            False,
            "once",
            1,
            "first_post",
            "human",
            "general",
        ),
        (
            "helpful_answer",
            "Answer a question",
            "Reply to a question in #i-need-advice-or-help. Earn 2 Roo Points when the questioner marks your reply useful, once per question.",
            2,
            2,
            False,
            "post",
            1,
            "answer",
            "human",
            "help",
        ),
        (
            "report_bug",
            "Report a useful, reproducible bug",
            "Describe the expected result, actual result, steps and platform.",
            3,
            3,
            False,
            "week",
            3,
            "bug",
            "human",
            "bugs",
        ),
        (
            "fix_bug",
            "Fix a small, agreed bug",
            "Deliver a tested change accepted by the owner.",
            12,
            24,
            True,
            "deliverable",
            1,
            "fix",
            "human",
            None,
        ),
        (
            "test_product",
            "Test an MLAI app or website flow",
            "Complete the requested checklist and share observations.",
            3,
            3,
            True,
            "deliverable",
            1,
            "test",
            "human",
            None,
        ),
        (
            "event_recap",
            "Write an event recap",
            "Create a short, useful recap accepted by the content lead.",
            6,
            6,
            True,
            "deliverable",
            1,
            "recap",
            "human",
            None,
        ),
        (
            "newsletter_article",
            "Write an article for the MLAI newsletter",
            "Submit a funny or interesting article for the MLAI newsletter. "
            "Earn 12 Roo Points if your article is published in the newsletter. "
            "The team confirms publication before awarding points.",
            12,
            12,
            False,
            "deliverable",
            1,
            "newsletter_article",
            "human",
            None,
        ),
        (
            "buy_merch",
            "Buy MLAI merch",
            "Optional Supporter milestone after fulfilment; no rank points.",
            0,
            0,
            False,
            "once",
            1,
            "merch",
            "merch",
            None,
        ),
    )
    return {
        key: dict(
            key=key,
            title=title,
            description=description,
            reward_roo=str(reward),
            reward_max_roo=str(maximum),
            requires_attendance=attendance,
            period=period,
            cap=cap,
            cap_group=group,
            verification=verification,
            channel_key=channel,
            repeat_label=(
                "Once per verified ABN per month" if key == "monthly_startup_update" else
                "Once per person per question" if key == "helpful_answer" else
                "Once per member" if period == "once" else
                "Once per post" if period == "post" else f"Up to {cap} per {period}"
            ),
        )
        for key, title, description, reward, maximum, attendance, period, cap, group, verification, channel in rows
    }


def next_actions(actions, limit=3):
    """Select a small deterministic next-level checklist, never infer completion."""
    actionable = [
        item for item in actions if item.get("eligible") and not item.get("completed") and item["key"] != "monthly_learning_update"
    ]
    priority = {
        "introduce_yourself": 0,
        "boost_startup": 1,
        "attend_first_event": 2,
        "coworking_induction": 3,
    }
    return sorted(
        actionable,
        key=lambda item: (
            item.get("priority", priority.get(item["key"], 10)),
            item["key"],
        ),
    )[:limit]
