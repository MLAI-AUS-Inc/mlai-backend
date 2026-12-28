"""The optional article presentation agreement between the editor and the website worker.

The saved program and its proven binding travel together. Withdrawal of the binding
never modifies a page, a founder's draft or the bytes we keep for removal.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping
import zlib

QUICK_ANSWERS = "quick-answers-1"
ARTICLE_COMPONENTS = "article-components-1"
_BOTH = (QUICK_ANSWERS, ARTICLE_COMPONENTS)
ARTICLE_NATIVE = "article-native-1"
_NATIVE = (*_BOTH, ARTICLE_NATIVE)
_VARIANTS = ("rail", "band", "panels", "rules")
_FIELDS = {"schema", "method_digest", "scope_digest", "revision", "content_digest", "variant", "nodes"}


def method_digest(method: Mapping) -> str:
    """Include the whole saved method, including its files and the design it proved."""
    encoded = json.dumps(method, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def scope_digest(connection, setup) -> str:
    """The destination of this particular approval, even on reconnect to the same code."""
    return method_digest({
        "organization": str(connection.organization_id), "id": str(connection.pk),
        "generation": connection.generation, "configuration_version": connection.configuration_version,
        "repository": connection.github_repo, "repository_id": connection.repository_id, "branch": connection.branch,
        "app_folder": connection.app_root, "site_url": connection.site_url,
        "address": setup.facts.get("address") or connection.site_url or connection.organization.domain or "",
    })


def _recipe(method: Any) -> bool:
    if not isinstance(method, Mapping) or method.get("format") != "mlai-method-1":
        return False
    binding, files = method.get("quick_answers"), method.get("files")
    return (isinstance(files, Mapping) and isinstance(files.get("add_article.py"), str) and bool(files["add_article.py"])
            and isinstance(binding, Mapping) and set(binding) in ({"variant", "accent"}, {"variant", "accent", "native"}) and binding["variant"] in _VARIANTS
            and isinstance(binding["accent"], str) and re.fullmatch("#[a-f0-9]{6}", binding["accent"]) is not None)


def supports_components(method: Any) -> bool:
    """Only the closed catalogue for this exact, proved site recipe is allowed."""
    if not _recipe(method):
        return False
    from founder_articles.component_spec import kit

    expected = _NATIVE if "native" in method["quick_answers"] else _BOTH
    try:
        return method.get("capabilities") == list(expected) and method.get("article_components") == kit(method["quick_answers"])
    except (ValueError, TypeError, KeyError):
        return False


def supports_native(method: Any) -> bool:
    """An inherited or stale catalogue cannot opt a site into source-derived rendering."""
    return supports_components(method) and method["capabilities"] == list(_NATIVE)


def supported(method: Any) -> bool:
    """Both generations support Quick Answers. A partial catalogue is not a v1 method."""
    if isinstance(method, Mapping) and method.get("capabilities") == [QUICK_ANSWERS]:
        return "article_components" not in method and _recipe(method) and "native" not in method["quick_answers"]
    return supports_components(method)


def plain(method: Mapping) -> dict:
    """Remove only the pilot fields. Preserve the program and all unrelated fields."""
    result = dict(method)
    result.pop("quick_answers", None)
    result.pop("article_components", None)
    if isinstance(result.get("capabilities"), list) and any(value in _NATIVE for value in result["capabilities"]):
        others = [value for value in result.pop("capabilities") if value not in _NATIVE]
        if others:
            result["capabilities"] = others
    return result


def proved_method(setup: Mapping, *, connected: bool, components: bool = False):
    """A heartbeat, an older look or a failed phone check can't enrol a website."""
    method = setup["method"]
    if not isinstance(method, Mapping):
        return method
    facts, commit = setup.get("facts"), setup.get("prepared_commit")
    look = facts.get("look_of") if isinstance(facts, Mapping) else None
    if not (connected and supported(method) and setup.get("look") and commit and isinstance(look, Mapping)
            and look.get("commit") == commit and look.get("their_code")):
        return plain(method)
    proofs = [setup.get("quick_answers_proof")]
    if "article_components" in method:
        if not components:
            return plain(method)
        proofs.append(setup.get("article_components_proof"))
    digest = method_digest(method)
    if all(isinstance(proof, Mapping) and proof.get("phone") is True and proof.get("computer") is True
           and proof.get("method_digest") == digest for proof in proofs):
        return method
    return plain(method)


def same_look(before, after) -> bool:
    """Repacking an unchanged page must not break existing review references."""
    if not before or not after:
        return False
    if bytes(before) == after:
        return True
    from founder_articles.look import read

    try:
        old, new = read(before), read(after)
        return old.of_website and new.of_website and old.page == new.page and old.blocks == new.blocks
    except (AttributeError, RecursionError, ValueError, TypeError, zlib.error):
        return False


def matches(package: Mapping, connection, setup) -> bool:
    """Stale or malformed packages cannot be downgraded to ordinary delivery."""
    if "presentation" not in package:
        return True
    plan = package["presentation"]
    try:
        if (not isinstance(plan, Mapping) or set(plan) != _FIELDS or not isinstance(plan["nodes"], list)
                or connection is None or setup is None or setup.connection_id != connection.pk):
            return False
        if plan["schema"] == ARTICLE_COMPONENTS:
            from founder_articles.component_spec import MAX_BYTES, MAX_NODES

            if not 1 <= len(plan["nodes"]) <= MAX_NODES or len(json.dumps(plan).encode()) > MAX_BYTES or not supports_components(setup.method):
                return False
        elif (plan["schema"] != QUICK_ANSWERS or not 5 <= len(plan["nodes"]) <= 64
              or len(json.dumps(plan).encode()) > 32_768 or not supported(setup.method)):
            return False
        return (package.get("format") == "mlai-article-2"
                and all(re.fullmatch("[a-f0-9]{64}", plan[field]) for field in ("content_digest", "revision"))
                and plan.get("method_digest") == method_digest(setup.method)
                and plan.get("scope_digest") == scope_digest(connection, setup)
                and plan.get("variant") == setup.method["quick_answers"]["variant"]
                and package.get("version") == method_digest(plan))
    except (ValueError, TypeError, RecursionError):
        return False


def stamp(connection, setup) -> str:
    """Small, private identity for the last check before issuing a write token."""
    if setup is None or setup.connection_id != connection.pk or not supported(setup.method):
        return ""
    return method_digest({"scope": scope_digest(connection, setup), "method": method_digest(setup.method)})


def proved_change(row, schema: str | None = None) -> bool:
    """The worker checked the exact version and saved its rendered answer fingerprint."""
    return ((not schema or row.checked.get("presentation_schema", QUICK_ANSWERS) == schema)
            and row.checked.get("passed") is True and row.checked.get("presentation") == row.article_version
            and isinstance(row.checked.get("answers"), str) and re.fullmatch("[a-f0-9]{64}", row.checked["answers"]) is not None)


def enhanced(request: Mapping) -> bool:
    """Includes replay of the previously published package, even when today's is plain."""
    return (any("presentation" in package for package in request.get("articles") or ())
            or any("presentation" in package for package in (request.get("live") or {}).values()))


def native_program(setup) -> bool:
    """A saved program can use the native reader even after a look refresh retires its styling."""
    return bool(setup and setup.method and (getattr(setup, "facts", {}).get("requires_article_native") is True or supports_native(setup.method)))


def required(request: Mapping, rows, *, taking_out: bool = False, setup=None, uses_method: bool = False) -> tuple[str, ...]:
    """The strongest requirement wins across the batch, live replay and changes being removed."""
    if request.get("requires_article_native") is True or (uses_method and native_program(setup)):
        return _NATIVE
    components = request.get("requires_article_components") is True
    needs_answers = False
    for package in (*(request.get("articles") or ()), *(request.get("live") or {}).values()):
        if "presentation" in package:
            plan = package["presentation"]
            components |= not isinstance(plan, Mapping) or plan.get("schema") != QUICK_ANSWERS
            needs_answers = True
    wanted = {str(package.get("article_id")) for package in request.get("articles") or ()}
    for row in rows:
        if "presentation" in row.checked and (taking_out or row.article_id in wanted):
            if row.checked.get("presentation_native") is True:
                return _NATIVE
            components |= row.checked.get("presentation_schema") == ARTICLE_COMPONENTS
            needs_answers = True
    if not (needs_answers or components):
        return ()
    if native_program(setup):
        return _NATIVE
    # A v1 worker can't approve even Quick Answers against the two-capability method.
    return _BOTH if components or setup and supports_components(setup.method) else (QUICK_ANSWERS,)


def current(request: Mapping, connection, setup, live) -> bool:
    """A live page made by this pilot needs its exact old package for an edit."""
    if any(not matches(package, connection, setup) for package in request.get("articles") or ()):
        return False
    replay = request.get("live") or {}
    if any(not matches(package, connection, setup) for package in replay.values()):
        return False
    wanted = {str(package.get("article_id")) for package in request.get("articles") or ()}
    newest = {row.article_id: row for row in live if row.article_id in wanted}
    if any("presentation" in package and article not in newest for article, package in replay.items()):
        return False
    for article, row in newest.items():
        previous = replay.get(article, {})
        if "presentation" in row.checked or "presentation" in previous:
            if ("presentation" not in previous or previous.get("article_id") != article
                    or previous.get("version") != row.article_version or not proved_change(row, previous["presentation"]["schema"])):
                return False
    return True
