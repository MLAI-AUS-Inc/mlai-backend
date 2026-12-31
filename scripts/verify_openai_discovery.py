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
SOCIALS = {"get_social_calendar": "socials:schedule", "schedule_social_post": "socials:schedule"}
LIVE = SOCIALS | {name: "socials:schedule" for name in (
    "upload_social_media", "preview_social_campaign", "schedule_social_campaign")}
PROFILES = {"drafts": SCOPES, "socials": SOCIALS, "combined": SCOPES | SOCIALS,
            "live-socials": LIVE, "live-combined": SCOPES | LIVE}
FILES = {"upload_social_media": "file", "preview_social_campaign": "files", "schedule_social_campaign": "files"}
WRITES = {"upload_social_media", "schedule_social_campaign", "schedule_social_post"}
PAIRED_READ = {
    "startup:draft:write": "startup:brief:read",
    "article:draft:write": "article:read",
}


def expected_scopes(scope):
    """Both permissions are required for a safe edit of the latest revision."""
    return [PAIRED_READ[scope], scope] if scope in PAIRED_READ else [scope]


USAGE = "Usage: python3 verify_openai_discovery.py [--socials | --combined | --live-socials | --live-combined] FILE | --self-test"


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


def verify(raw: bytes, profile="drafts") -> None:
    scopes = PROFILES[profile]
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
        if not isinstance(name, str) or name not in scopes:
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

        scope = scopes[name]
        expected = [{"type": "oauth2", "scopes": expected_scopes(scope)}]
        for prefix, obj in (("", tool), ("_meta.", tool.get("_meta"))):
            if not isinstance(obj, dict) or obj.get("securitySchemes") != expected:
                raise Invalid(f"{at}.{prefix}securitySchemes: expected OAuth2 {expected_scopes(scope)}")

        if name in FILES:
            field = FILES[name]
            if tool["_meta"].get("openai/fileParams") != [field]:
                raise Invalid(f"{at}: missing native file metadata")
            item = schema.get("properties", {}).get(field, {})
            if field == "files":
                if item.get("type") != "array":
                    raise Invalid(f"{at}: expected array of files")
                item = item.get("items", {})
            if (item.get("type") != "object" or set(item.get("required", [])) != {"download_url", "file_id"}
                    or any(item.get("properties", {}).get(k, {}).get("type") != "string"
                           for k in ("download_url", "file_id", "mime_type", "file_name"))):
                raise Invalid(f"{at}: malformed native file schema")
        annotations = tool.get("annotations")
        if not isinstance(annotations, dict):
            raise Invalid(f"{at}.annotations: expected an object")
        write = scope.endswith(":write") or name in WRITES
        hints = {"readOnlyHint": not write, "destructiveHint": write, "openWorldHint": name in LIVE}
        if name in LIVE:
            hints["idempotentHint"] = True
        for key, flag in hints.items():
            if annotations.get(key) is not flag:
                raise Invalid(f"{at}.annotations.{key}: expected {str(flag).lower()}")

    if seen != scopes.keys():
        raise Invalid(f"Missing {len(scopes) - len(seen)} required tool(s)")


def self_test(profile):
    scopes = PROFILES[profile]
    tools = []
    for name, scope in scopes.items():
        write = name in WRITES or scope.endswith(":write")
        schemes = [{"type": "oauth2", "scopes": expected_scopes(scope)}]
        tools.append({
            "name": name, "title": "Example", "description": "Synthetic fixture",
            "inputSchema": {"type": "object"},
            "securitySchemes": schemes, "_meta": {"securitySchemes": schemes},
            "annotations": {"readOnlyHint": not write, "destructiveHint": write,
                            "openWorldHint": name in LIVE,
                            **({"idempotentHint": True} if name in LIVE else {})},
        })

        if name in FILES:
            item = {"type": "object", "required": ["file_id", "download_url"],
                    "properties": {k: {"type": "string"} for k in ("file_id", "download_url", "mime_type", "file_name")}}
            field = FILES[name]
            tools[-1]["_meta"]["openai/fileParams"] = [field]
            tools[-1]["inputSchema"]["properties"] = {field: item if field == "file" else {"type": "array", "items": item}}

    def encode(obj):
        return json.dumps(obj).encode()

    valid = {"tools": tools}
    verify(encode(valid), profile)
    verify(encode({"jsonrpc": "2.0", "id": 1, "result": valid}), profile)

    def reject(raw):
        try:
            verify(raw, profile)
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
    if args == ["--self-test"]:
        for profile in PROFILES:
            self_test(profile)
        print("PASS: synthetic self-tests for all profiles")
        return 0
    profile = "drafts"
    if args and args[0] in ("--socials", "--combined", "--live-socials", "--live-combined"):
        profile, args = args[0][2:], args[1:]
    if len(args) != 1 or args[0].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        verify(Path(args[0]).read_bytes(), profile)
        print(f"PASS: {profile} discovery ({len(PROFILES[profile])} tools)")
    except Invalid as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    except (OSError, MemoryError, OverflowError):
        print("FAIL: cannot read or process export", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
