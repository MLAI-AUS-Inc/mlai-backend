"""The stamp on every run and the keys that only the backend writes (IF-P2-26, IF-P2-28).

Every dispatch stamps the run request (:func:`stamp_run_request`) under
``self_heal_policy_v1``. Until the end of December 2026 many startups had an
older My startup. A run of theirs says ``legacy`` there or has no stamp at all:
it is history, and nothing repairs it or writes to anybody about it.

This module imports nothing from the rest of ``content_factory`` at module
level, so the cohort and editorial modules can import its constants.
"""
from __future__ import annotations

from functools import lru_cache
import importlib

from django.conf import settings

# IF-P2-28: result keys the backend writes; a CF snapshot never drops or changes them.
P2_BACKEND_RESULT_KEYS = frozenset({"self_heal_v1", "staff_actions_v1"})
# IF-P2-26: run-request keys the backend owns; a snapshot never introduces or changes them.
# ``saved_article`` marks a run whose draft is kept in founder_articles. ``merge_policy`` stands on older runs only.
P2_BACKEND_REQUEST_KEYS = frozenset({"self_heal_policy_v1", "merge_policy", "saved_article", "startup_website_scope"})
# IF-P2-28: pillar_strategy keys that are backend bookkeeping, never strategy.
RESEARCH_WORKSPACE_RESET_KEY = "research_workspace_reset_v1"
P2_PRIVATE_STRATEGY_KEYS = ('self_heal', 'startup_team', 'founder_notices', 'founder_funnel', 'first_article_commands', 'paid_article_commands', 'founder_run_commands_v1', 'editorial_catalog_commands_v1', 'founder_library_commands_v1', 'founder_review_commands_v1', RESEARCH_WORKSPACE_RESET_KEY,
                            # Plan F1: the test-organisation marker (content_factory.founder_test_orgs).
                            'test_organization')

STAMP_KEY = "self_heal_policy_v1"
STAMP_VERSION = 1


@lru_cache(maxsize=None)
def _optional(module: str, name: str):
    """The provider function ``module.name``, or None while that package is missing (IF-P2-24)."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError):
        return None


def policy_v2_applies(organization) -> bool:
    """True when ``ARTICLES_FAILURE_POLICY_V2_ENABLED`` is on: for every startup."""
    return bool(getattr(settings, "ARTICLES_FAILURE_POLICY_V2_ENABLED", False))


def policy_stamp(organization) -> dict:
    """The run-request stamp for ``organization`` as it stands now (IF-P2-26)."""
    return {"version": STAMP_VERSION, "cohort": "p2",
            "failure_policy": "v2" if policy_v2_applies(organization) else "pre_p2"}


def stamp_run_request(payload: dict, *, organization) -> dict:
    """Stamp ``payload`` in place with the policy, and return it. A stamp that is there stays as it is."""
    if isinstance(payload, dict) and STAMP_KEY not in payload:
        payload[STAMP_KEY] = policy_stamp(organization)
    return payload
