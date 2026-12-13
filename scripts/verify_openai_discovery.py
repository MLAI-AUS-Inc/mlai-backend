#!/usr/bin/env python3
"""Offline MLAI full-consent tools/list check. Python 3.11+, standard library."""

import json
import sys
from pathlib import Path

SCOPES = {
    "list_startups": "startup:brief:read",
    "get_startup_account": "startup:brief:read",
    "get_monthly_update_brief": "startup:brief:read",
    "get_draft_status": "startup:brief:read",
    "save_narrative_draft": "startup:draft:write",
    "list_articles": "article:read",
    "get_article_draft": "article:read",
    "revise_article_draft": "article:draft:write",
}
PAIRED_READ = {
    "startup:draft:write": "startup:brief:read",
    "article:draft:write": "article:read",
}


def expected_scopes(scope):
    """Both permissions are required for a safe edit of the latest revision."""
    return [PAIRED_READ[scope], scope] if scope in PAIRED_READ else [scope]


USAGE = "Usage: python3 verify_openai_discovery.py FILE | --self-test"


class Invalid(Exception):
    """Only fixed diagnostics and array positions may appear here."""


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise Invalid("Duplicate JSON key")
        obj[key] = value
    return obj


def reject_constant(_):
    raise Invalid("Non-standard JSON number")


def verify(raw: bytes) -> None:
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                         parse_constant=reject_constant)
    except (ValueError, RecursionError):
        raise Invalid("Invalid UTF-8, malformed JSON or excessive nesting") from None

    if not isinstance(doc, dict) or "error" in doc:
        raise Invalid("Expected a successful tools/list object")
    if ("tools" in doc) == ("result" in doc):
        raise Invalid("Supply exactly one of tools or result.tools")
    if "jsonrpc" in doc and (doc["jsonrpc"] != "2.0" or "result" not in doc):
        raise Invalid("Expected a JSON-RPC 2.0 result")
    result = doc.get("result", doc)
    if not isinstance(result, dict) or "error" in result:
        raise Invalid("Invalid result object")
    if result.get("nextCursor") is not None:
        raise Invalid("Incomplete discovery: combine all pages first")
    tools = result.get("tools")
    if not isinstance(tools, list):
        raise Invalid("Expected a tools array")

    seen = set()
    for i, tool in enumerate(tools):
        at = f"tools[{i}]"
        if not isinstance(tool, dict):
            raise Invalid(f"{at}: expected an object")
        name = tool.get("name")
        if not isinstance(name, str) or name not in SCOPES:
            raise Invalid(f"{at}: missing or unexpected tool name")
        if name in seen:
            raise Invalid(f"{at}: duplicate tool")
        seen.add(name)
        for field in ("title", "description"):
            value = tool.get(field)
            if not isinstance(value, str) or not value.strip():
                raise Invalid(f"{at}.{field}: expected nonblank text")
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise Invalid(f"{at}.inputSchema: expected an object schema")

        scope = SCOPES[name]
        expected = [{"type": "oauth2", "scopes": expected_scopes(scope)}]
        for prefix, obj in (("", tool), ("_meta.", tool.get("_meta"))):
            if not isinstance(obj, dict) or obj.get("securitySchemes") != expected:
                raise Invalid(f"{at}.{prefix}securitySchemes: expected OAuth2 {expected_scopes(scope)}")

        annotations = tool.get("annotations")
        if not isinstance(annotations, dict):
            raise Invalid(f"{at}.annotations: expected an object")
        write = scope.endswith(":write")
        hints = {"readOnlyHint": not write, "destructiveHint": write, "openWorldHint": False}
        for key, flag in hints.items():
            if annotations.get(key) is not flag:
                raise Invalid(f"{at}.annotations.{key}: expected {str(flag).lower()}")

    if seen != SCOPES.keys():
        raise Invalid(f"Missing {len(SCOPES) - len(seen)} required tool(s)")


def self_test():
    tools = []
    for name, scope in SCOPES.items():
        write = name in ("save_narrative_draft", "revise_article_draft")
        schemes = [{"type": "oauth2", "scopes": expected_scopes(scope)}]
        tools.append({
            "name": name, "title": "Example", "description": "Synthetic fixture",
            "inputSchema": {"type": "object"},
            "securitySchemes": schemes, "_meta": {"securitySchemes": schemes},
            "annotations": {"readOnlyHint": not write, "destructiveHint": write,
                            "openWorldHint": False},
        })

    def encode(obj):
        return json.dumps(obj).encode()

    valid = {"tools": tools}
    verify(encode(valid))
    verify(encode({"jsonrpc": "2.0", "id": 1, "result": valid}))

    def reject(raw):
        try:
            verify(raw)
        except Invalid:
            return
        raise Invalid("Self-test accepted an invalid fixture")

    for raw in (b"{", b"\xff", b'{"tools":[],"tools":' + encode(tools) + b"}",
                b'{"x":NaN,"tools":' + encode(tools) + b"}"):
        reject(raw)
    for obj in (None, {"result": []}, {"tools": {}}, {"tools": tools[1:]},
                {"tools": tools[:-1] + [tools[0]]}, valid | {"error": {}},
                valid | {"result": valid}, valid | {"nextCursor": "more"}):
        reject(encode(obj))

    for i, tool in enumerate(tools):
        hints = tool["annotations"]
        changes = [
            {"name": "unexpected"}, {"title": " "}, {"description": None},
            {"inputSchema": []}, {"inputSchema": {"type": "string"}},
            {"securitySchemes": tool["securitySchemes"] + [{"type": "noauth"}]},
            {"_meta": None}, {"annotations": None},
        ]
        for schemes in ([], [{"type": "oauth2", "scopes": ["article:publish"]}]):
            changes.extend([{"securitySchemes": schemes}, {"_meta": {"securitySchemes": schemes}}])
        if tool["name"] in ("save_narrative_draft", "revise_article_draft"):
            write_only = [{"type": "oauth2", "scopes": [SCOPES[tool["name"]]]}]
            changes.append({"securitySchemes": write_only, "_meta": {"securitySchemes": write_only}})
        for key, flag in hints.items():
            for wrong in (not flag, int(flag), None):
                changes.append({"annotations": hints | {key: wrong}})
        for change in changes:
            reject(encode({"tools": tools[:i] + [tool | change] + tools[i + 1:]}))


def main(args):
    if args in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    if len(args) != 1 or (args[0].startswith("-") and args[0] != "--self-test"):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        if args == ["--self-test"]:
            self_test()
            print("PASS: synthetic self-tests")
        else:
            verify(Path(args[0]).read_bytes())
            print("PASS: eight-tool full-consent discovery")
    except Invalid as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    except (OSError, MemoryError, OverflowError):
        print("FAIL: cannot read or process export", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
