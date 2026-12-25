"""P2 registry policy reads for the backend (IF-P2-04, IF-P2-05, IF-P2-06).

Pure functions over ``website_failure_contract.load_registry()``. The registry's
``by_code`` is the pre-P2 view that every existing reader uses; this module is
the one place backend code reads the P2 view (``by_code_v2``), and only for a
startup P2 applies to (``p2_foundation``) while
``ARTICLES_FAILURE_POLICY_V2_ENABLED`` is on. It never asks the database.
"""
from __future__ import annotations

from copy import deepcopy

from . import p2_foundation
from .website_failure_contract import canonical_action, load_registry

WORKING = "working"
STOPPED = "stopped"


def _policy_v2_for(organization) -> bool:
    return organization is not None and p2_foundation.policy_v2_applies(organization)


def effective_entry(code: str | None, organization=None) -> dict | None:
    """The registry entry P2 code reads for ``code`` (IF-P2-03); None when unregistered or None.

    The raw P2 entry only with ``ARTICLES_FAILURE_POLICY_V2_ENABLED`` on and a
    startup P2 applies to; otherwise the pre-P2 view, exactly what ``by_code``
    gives every existing reader.
    """
    if not isinstance(code, str):
        return None
    registry = load_registry()
    view = registry["by_code_v2"] if _policy_v2_for(organization) else registry["by_code"]
    entry = view.get(code)
    return deepcopy(entry) if entry is not None else None


def failure_class(code: str | None, organization=None) -> str | None:
    """The effective class of ``code`` for ``organization``, or None when unregistered."""
    entry = effective_entry(code, organization)
    return entry["failure_class"] if entry else None


def is_registered(code: str | None) -> bool:
    """Whether ``code`` (or an alias of it) is a registered causal code."""
    return isinstance(code, str) and code in load_registry()["by_code_v2"]


def founder_copy_id(code: str | None) -> str:
    """The code's founder copy id; ``"working"`` for None or an unregistered code.

    The same in both views (IF-P2-03).
    """
    entry = load_registry()["by_code_v2"].get(code) if isinstance(code, str) else None
    return entry["founder_copy_id"] if entry and entry.get("founder_copy_id") else WORKING


def canonical_action_id(action_id: str | None) -> str | None:
    """An alias resolves to its canonical ask; a canonical ask is itself; retired or unknown is None."""
    return canonical_action(load_registry(), action_id)


def _engine_will_act(self_heal) -> bool:
    """The ``self_heal_v1`` receipt says the engine will still act on this item."""
    return (isinstance(self_heal, dict) and self_heal.get("mode") == "policy" and not self_heal.get("capped")
            and bool(self_heal.get("next_at")))


def copy_id_for(code: str | None, *, organization, terminal: bool, self_heal: dict | None) -> str | None:
    """The founder copy id for an item, or None to keep today's line (IF-P2-06).

    None unless ``ARTICLES_FAILURE_POLICY_V2_ENABLED`` is on and P2 applies to
    the startup. Otherwise a needs_user code gives its ask id; a terminal item
    gives ``stopped`` unless its ``self_heal_v1`` receipt says the engine will
    still act; anything else, an unregistered or missing code included, gives
    the code's ``founder_copy_id`` (``working`` when unregistered). Callers
    apply the journey's Done and Your turn rules first.
    """
    if not _policy_v2_for(organization):
        return None
    from . import no_generic_stop
    if (terminal and not _engine_will_act(self_heal) and no_generic_stop.enabled()
            and no_generic_stop.generic_stop_reason(code, organization)):
        # B10: a missing, generic or unregistered code, or an ask with no
        # action, is ours to fix.
        return no_generic_stop.FIXING
    entry = effective_entry(code, organization)
    if entry is not None and entry["failure_class"] == "needs_user":
        copy_id = entry.get("founder_copy_id")
        if isinstance(copy_id, str) and copy_id.startswith("ask_"):
            return copy_id
        ask = canonical_action_id(entry.get("action_id"))
        return f"ask_{ask}" if ask else founder_copy_id(code)
    if terminal and not _engine_will_act(self_heal):
        return STOPPED
    return founder_copy_id(code)


def limits() -> dict:
    """Registry ``limits`` plus the retry_same_step backoff and its ceiling (IF-P2-01 item 5)."""
    registry = load_registry()
    retry = registry["policies"]["retry_same_step"]
    return {**deepcopy(registry.get("limits", {})), "backoff_minutes": list(retry["backoff_minutes"]),
            "max_elapsed_hours": retry["max_elapsed_hours"]}
