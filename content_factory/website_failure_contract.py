"""Pure, versioned Articles causal failures; delivery policy belongs to B5.

All public projection is opt-in. Reading a historical receipt never schedules work.
The registry is the authority for class/retryability, not exception text or HTTP alone.
"""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from typing import Any


SOURCE_CONTRACT_ROOT = Path(__file__).resolve().parents[1] / "contracts"
PACKAGED_CONTRACT_ROOT = Path(__file__).resolve().parents[1] / "contracts"
CONTRACT_ROOT = SOURCE_CONTRACT_ROOT if (SOURCE_CONTRACT_ROOT / "failure-codes.json").is_file() else PACKAGED_CONTRACT_ROOT
# P2 (IF-P2-03): the registry file holds the P2 values. This overlay, vendored
# byte for byte from Content Factory, restores today's class, policy and action
# id for every reclassified code, so `by_code` (the view every existing reader
# uses) keeps exactly the pre-P2 semantics. `by_code_v2` holds the raw entries.
PRE_P2_OVERLAY_PATH = Path(__file__).resolve().parent / "failure_registry_pre_p2.json"
PRE_P2_OVERLAY_RESERVED_KEYS = frozenset({"actions", "source_revision"})
OVERLAY_FIELDS = frozenset({"failure_class", "retry_policy", "action_id", "retryable"})
# Five codes P2 registers that a pre-P2 Content Factory path already emits. This
# backend did not know them before P2, so its pre-P2 view leaves them out: every
# existing reader keeps today's unregistered (drift) path for them. Their
# overlay entry (the unregistered stop) is CF's own pre-P2 reading of the same
# fact. `by_code_v2` holds their P2 entries.
EMITTED_BEFORE_P2 = frozenset({
    "HOSTED_PREVIEW_UNAVAILABLE", "INVALID_NEXT_APP_ROUTE_PATH", "NEXT_APP_ROOT_LAYOUT_MISSING",
    "NEXT_ROUTE_ROOT_NOT_DETECTED", "render_dependency_contract_violation",
})
CLASSES = ("transient", "waiting", "repairable", "strategy", "needs_user", "unsupported")


class FailureContractError(ValueError):
    """A bounded contract diagnosis, never a raw provider message."""


def canonical_bytes(value: Any) -> bytes:
    """Deterministic JSON for fingerprints, independent of wire formatting."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


@lru_cache(maxsize=1)
def load_registry() -> dict:
    """Load and validate immutable canonical files without network or settings."""
    raw = (CONTRACT_ROOT / "failure-codes.json").read_bytes()
    registry = json.loads(raw)
    if (any(type(registry.get(key)) is not int or registry[key] != 1 for key in ("schema_version", "registry_version", "fingerprint_version")) or
            set(registry.get("classes", [])) != set(CLASSES)):
        raise FailureContractError("invalid_registry_version")
    codes = {}
    for entry in registry["codes"]:
        code = entry["code"]
        if (code in codes or entry["failure_class"] not in CLASSES or entry["retry_policy"] not in registry["policies"] or
                registry["policies"][entry["retry_policy"]]["class"] != entry["failure_class"] or
                entry["legacy"]["failure_class"] not in CLASSES or type(entry["legacy"]["retryable"]) is not bool):
            raise FailureContractError("invalid_registry_entry")
        codes[code] = entry
    for entry in registry["codes"]:
        for alias in entry.get("aliases", []):
            if alias in codes:
                raise FailureContractError("ambiguous_registry_alias")
            codes[alias] = entry
    overlay = _load_pre_p2_overlay(registry, codes)
    views: dict[str, dict] = {}
    pre_view = {}
    for name, entry in codes.items():
        if entry["code"] in EMITTED_BEFORE_P2:
            continue
        values = overlay.get(entry["code"])
        if values is None:
            pre_view[name] = entry
            continue
        if entry["code"] not in views:
            views[entry["code"]] = {**deepcopy(entry), "failure_class": values["failure_class"],
                                    "retry_policy": values["retry_policy"], "action_id": values["action_id"]}
        pre_view[name] = views[entry["code"]]
    registry["by_code"] = pre_view
    registry["by_code_v2"] = codes
    registry["sha256"] = hashlib.sha256(raw).hexdigest()
    return registry


def _load_pre_p2_overlay(registry: dict, codes: dict) -> dict:
    """Today's view per code, validated against the raw registry.

    A missing, unreadable or malformed overlay fails closed: without it every
    reader would silently take the P2 view, which the pre-P2 guarantee forbids.
    """
    try:
        overlay = json.loads(PRE_P2_OVERLAY_PATH.read_bytes())
    except (OSError, ValueError):
        raise FailureContractError("invalid_registry_overlay") from None
    actions = overlay.get("actions") if isinstance(overlay, dict) else None
    if not isinstance(actions, dict) or any(not isinstance(key, str) or not isinstance(label, str)
                                            for key, label in actions.items()):
        raise FailureContractError("invalid_registry_overlay")
    views = {}
    for name, values in overlay.items():
        if name in PRE_P2_OVERLAY_RESERVED_KEYS:
            continue
        entry = codes.get(name)
        if (entry is None or entry["code"] != name or not isinstance(values, dict) or set(values) != OVERLAY_FIELDS or
                values["failure_class"] not in CLASSES or values["retry_policy"] not in registry["policies"] or
                registry["policies"][values["retry_policy"]]["class"] != values["failure_class"] or
                type(values["retryable"]) is not bool or values["retryable"] != (values["failure_class"] == "transient") or
                (values["action_id"] is not None and values["action_id"] not in actions) or
                (values["failure_class"] == "needs_user") != (values["action_id"] is not None)):
            raise FailureContractError("invalid_registry_overlay")
        views[name] = values
    return views


def canonical_action(registry: dict, action_id: Any) -> str | None:
    """An alias resolves to its canonical ask; a canonical ask is itself; a retired or unknown id has none."""
    if not isinstance(action_id, str):
        return None
    aliases = registry.get("action_aliases", {})
    if action_id in aliases:
        return aliases[action_id]
    return action_id if action_id in registry["actions"] else None
