"""Canonical workflow names that belong to the Vibe Marketing product."""

from django.db.models import Q

from .run_state import ARTICLE_WORKFLOWS

# Scans and setups for the older way onto a founder's website. Their rows stay in the database as history: nothing
# starts, continues or shows one.
RETIRED_WORKFLOWS = frozenset({"article_system_setup", "content_factory_scan", "hosted_native_verification", "repo_scan"})

VIBE_MARKETING_WORKFLOWS = frozenset(
    {
        "auto_discovery",
        "island_refresh",
        "content_factory_discovery",
        "article_generation",
        "direct_generate",
        "confirmed_topic",
        "daily_discovery",
        "startup_autofill",
        "website_baseline",
    }
)

# Topic research starts as "auto_discovery" today. Rows of the two older names still hold topics that founders found.
DISCOVERY_WORKFLOWS = frozenset(
    {"auto_discovery", "content_factory_discovery", "daily_discovery"}
)


def living_runs(prefix: str = "") -> Q:
    """Every run that somebody may still wait for: all kinds of work, and of articles only those kept in MLAI Chat.

    The other article runs wrote for the older website setup and are history, like that setup's own runs.
    """
    return (~Q(**{f"{prefix}workflow__in": sorted(RETIRED_WORKFLOWS | ARTICLE_WORKFLOWS)})
            | Q(**{f"{prefix}run_request__saved_article": True}))


def is_living(run) -> bool:
    """The same question about one run. A run that is history is shown as it was left, and nobody asks the worker."""
    if run.workflow in ARTICLE_WORKFLOWS:
        return isinstance(run.run_request, dict) and run.run_request.get("saved_article") is True
    return run.workflow not in RETIRED_WORKFLOWS
