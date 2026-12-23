"""Explicit-team MLAI Projects (NIP-WT) MCP tools, with revocable member authority."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from rest_framework.exceptions import PermissionDenied, ValidationError

from community_chat import mcp_relay as relay
from .config import PROJECTS_ADMIN_SCOPE, PROJECTS_READ_SCOPE, PROJECTS_WRITE_SCOPE, projects_mcp_enabled
from .oauth import key, lock, valid_grant

KIND_TEAM_STATE = 39100
KIND_PROJECT_STATE = 39101
KIND_ITEM_STATE = 39102
KIND_CYCLE_STATE = 39103
KIND_TEAM_SET = 44001
KIND_ITEM_CREATE = 44002
KIND_ITEM_EDIT = 44003
KIND_ITEM_LINKS = 44004
KIND_PROJECT_SET = 44005
KIND_COMMENT = 9

HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VALID_PROJECT_STATUSES = {"backlog", "planned", "started", "paused", "completed", "canceled"}
VALID_SIZES = {"XS", "S", "M", "L", "XL"}
VALID_RELATION_TYPES = {"blocks", "related", "duplicate_of"}


def _object_schema(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TEAM_ID = {"type": "string", "format": "uuid", "description": "An explicitly authorised tracker team UUID from list_project_teams."}
UUID_FIELD = {"type": "string", "format": "uuid"}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}
CATALOG_OP = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["add", "update", "archive"]},
        "id": UUID_FIELD,
        "name": {"type": "string", "minLength": 1, "maxLength": 256},
        "color": {"type": ["string", "null"], "pattern": "^#[0-9a-fA-F]{6}$"},
        "projectId": {"type": ["string", "null"], "format": "uuid"},
        "archived": {"type": "boolean"},
    },
    "required": ["action"],
    "additionalProperties": False,
}


def _definition(name, title, description, properties, required, *, write=False):
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": _object_schema(properties, required),
        "annotations": {
            "readOnlyHint": not write,
            "destructiveHint": write,
            "idempotentHint": True,
            "openWorldHint": write,
        },
    }


TOOLS = [
    _definition(
        "list_project_teams",
        "List authorised Projects teams",
        "List only explicitly authorised MLAI Projects tracker teams where your current device is still a member.",
        {},
        [],
    ),
    _definition(
        "get_project_team",
        "Get Projects team workflow, modules and labels",
        "Return a team's live identifier, version, workflow states, modules and labels.",
        {"teamId": TEAM_ID},
        ["teamId"],
    ),
    _definition(
        "list_projects",
        "List projects in a Projects team",
        "List projects (including status, target date and project-scoped modules/labels) visible to you in this team.",
        {"teamId": TEAM_ID, "includeArchived": {"type": "boolean", "default": False}},
        ["teamId"],
    ),
    _definition(
        "list_project_items",
        "List work items in a Projects team",
        "List work items in an authorised Projects team with optional project, module, label, state or text filters.",
        {
            "teamId": TEAM_ID,
            "projectId": UUID_FIELD,
            "moduleId": UUID_FIELD,
            "labelId": UUID_FIELD,
            "stateId": UUID_FIELD,
            "search": {"type": "string", "minLength": 1, "maxLength": 200},
            "includeArchived": {"type": "boolean", "default": False},
            "limit": LIMIT,
        },
        ["teamId"],
    ),
    _definition(
        "get_project_item",
        "Get one work item",
        "Return one work item by UUID or team-local key (for example MLAI-42).",
        {"teamId": TEAM_ID, "item": {"type": "string", "minLength": 1, "maxLength": 128}},
        ["teamId", "item"],
    ),
    _definition(
        "list_project_item_comments",
        "List comments on a work item",
        "Read comments attached to a work item's root creation event.",
        {"teamId": TEAM_ID, "itemId": UUID_FIELD, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}},
        ["teamId", "itemId"],
    ),
    _definition(
        "create_project_item",
        "Create a work item",
        "File a new work item in an authorised Projects team. Reuse requestId on retries to avoid duplicates.",
        {
            "teamId": TEAM_ID,
            "requestId": UUID_FIELD,
            "title": {"type": "string", "minLength": 1, "maxLength": 500},
            "itemId": UUID_FIELD,
            "description": {"type": "string", "maxLength": 64000},
            "projectId": UUID_FIELD,
            "stateId": UUID_FIELD,
            "stateName": {"type": "string", "minLength": 1, "maxLength": 64},
            "priority": {"type": "integer", "minimum": 0, "maximum": 4},
            "size": {"type": "string", "enum": sorted(VALID_SIZES)},
            "dueDate": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
            "moduleIds": {"type": "array", "items": UUID_FIELD, "maxItems": 100},
            "labelIds": {"type": "array", "items": UUID_FIELD, "maxItems": 100},
        },
        ["teamId", "requestId", "title"],
        write=True,
    ),
    _definition(
        "update_project_item",
        "Update a work item",
        "Edit fields on an existing work item using optimistic concurrency (baseVersion).",
        {
            "teamId": TEAM_ID,
            "requestId": UUID_FIELD,
            "itemId": UUID_FIELD,
            "baseVersion": {"type": "integer", "minimum": 1},
            "title": {"type": "string", "minLength": 1, "maxLength": 500},
            "description": {"type": ["string", "null"], "maxLength": 64000},
            "projectId": {"type": ["string", "null"], "format": "uuid"},
            "stateId": UUID_FIELD,
            "stateName": {"type": "string", "minLength": 1, "maxLength": 64},
            "priority": {"type": "integer", "minimum": 0, "maximum": 4},
            "size": {"type": ["string", "null"]},
            "dueDate": {"type": ["string", "null"]},
            "moduleIds": {"type": "array", "items": UUID_FIELD, "maxItems": 100},
            "labelIds": {"type": "array", "items": UUID_FIELD, "maxItems": 100},
            "archived": {"type": "boolean"},
            "deleted": {"type": "boolean"},
        },
        ["teamId", "requestId", "itemId", "baseVersion"],
        write=True,
    ),
    _definition(
        "link_project_item",
        "Add or remove work item links and relations",
        "Attach or remove HTTPS links and blocks/related/duplicate_of relations on a work item.",
        {
            "teamId": TEAM_ID,
            "requestId": UUID_FIELD,
            "itemId": UUID_FIELD,
            "addLinks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"url": {"type": "string", "maxLength": 2048}, "title": {"type": "string", "maxLength": 256}},
                    "required": ["url"],
                    "additionalProperties": False,
                },
                "maxItems": 20,
            },
            "removeLinks": {"type": "array", "items": {"type": "string", "maxLength": 2048}, "maxItems": 20},
            "addRelations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"type": {"type": "string", "enum": sorted(VALID_RELATION_TYPES)}, "item": UUID_FIELD},
                    "required": ["type", "item"],
                    "additionalProperties": False,
                },
                "maxItems": 20,
            },
            "removeRelations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"type": {"type": "string", "enum": sorted(VALID_RELATION_TYPES)}, "item": UUID_FIELD},
                    "required": ["type", "item"],
                    "additionalProperties": False,
                },
                "maxItems": 20,
            },
        },
        ["teamId", "requestId", "itemId"],
        write=True,
    ),
    _definition(
        "comment_project_item",
        "Comment on a work item",
        "Post a visibly attributed comment on a work item. Reuse requestId on retries.",
        {
            "teamId": TEAM_ID,
            "requestId": UUID_FIELD,
            "itemId": UUID_FIELD,
            "body": {"type": "string", "minLength": 1, "maxLength": 20000},
        },
        ["teamId", "requestId", "itemId", "body"],
        write=True,
    ),
    _definition(
        "manage_project_modules",
        "Manage project modules",
        "Add, rename, recolour or archive modules in an authorised Projects team (team admin/owner required).",
        {
            "teamId": TEAM_ID,
            "requestId": UUID_FIELD,
            "operations": {"type": "array", "items": CATALOG_OP, "minItems": 1, "maxItems": 50},
        },
        ["teamId", "requestId", "operations"],
        write=True,
    ),
    _definition(
        "manage_project_labels",
        "Manage project labels",
        "Add, rename, recolour or archive labels in an authorised Projects team (team admin/owner required).",
        {
            "teamId": TEAM_ID,
            "requestId": UUID_FIELD,
            "operations": {"type": "array", "items": CATALOG_OP, "minItems": 1, "maxItems": 50},
        },
        ["teamId", "requestId", "operations"],
        write=True,
    ),
    _definition(
        "create_or_update_project",
        "Create or update a project",
        "Create a new project or update an existing project's metadata in an authorised Projects team (team admin/owner required).",
        {
            "teamId": TEAM_ID,
            "requestId": UUID_FIELD,
            "projectId": UUID_FIELD,
            "baseVersion": {"type": "integer", "minimum": 1},
            "name": {"type": "string", "minLength": 1, "maxLength": 256},
            "description": {"type": ["string", "null"], "maxLength": 64000},
            "status": {"type": "string", "enum": sorted(VALID_PROJECT_STATUSES)},
            "targetDate": {"type": ["string", "null"]},
            "archived": {"type": "boolean"},
        },
        ["teamId", "requestId"],
        write=True,
    ),
]

TOOL_SCOPES = {
    "list_project_teams": PROJECTS_READ_SCOPE,
    "get_project_team": PROJECTS_READ_SCOPE,
    "list_projects": PROJECTS_READ_SCOPE,
    "list_project_items": PROJECTS_READ_SCOPE,
    "get_project_item": PROJECTS_READ_SCOPE,
    "list_project_item_comments": PROJECTS_READ_SCOPE,
    "create_project_item": PROJECTS_WRITE_SCOPE,
    "update_project_item": PROJECTS_WRITE_SCOPE,
    "link_project_item": PROJECTS_WRITE_SCOPE,
    "comment_project_item": PROJECTS_WRITE_SCOPE,
    "manage_project_modules": PROJECTS_ADMIN_SCOPE,
    "manage_project_labels": PROJECTS_ADMIN_SCOPE,
    "create_or_update_project": PROJECTS_ADMIN_SCOPE,
}
NAMES = frozenset(TOOL_SCOPES)


def _uuid(value, field):
    try:
        if not isinstance(value, str):
            raise ValueError
        return str(UUID(value))
    except ValueError as exc:
        raise ValidationError(f"Use a valid UUID for {field}.") from exc


def _uuid_list(values, field):
    if not isinstance(values, list) or len(values) > 100:
        raise ValidationError(f"Provide at most 100 UUIDs for {field}.")
    result = []
    seen = set()
    for item in values:
        uid = _uuid(item, field)
        if uid not in seen:
            seen.add(uid)
            result.append(uid)
    return result


def _parse_json_content(event):
    try:
        data = json.loads(event.get("content") or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _tag_value(event, name):
    for tag in event.get("tags", []):
        if isinstance(tag, list) and len(tag) >= 2 and tag[0] == name:
            return tag[1]
    return None


def _resources(principal):
    _, owner = relay.session_for(principal)
    origin, _ = relay.configuration()
    rows = principal.grant.get("project_teams")
    if not isinstance(rows, list) or not rows or len(rows) > 100:
        raise PermissionDenied("Reconnect and explicitly select Projects teams.")
    for item in rows:
        if not isinstance(item, dict) or item.get("relayUrl") != origin or item.get("ownerPubkey") != owner:
            raise PermissionDenied("The Projects connection belongs to a different identity or relay.")
        _uuid(item.get("id"), "teamId")
        _uuid(item.get("communityId"), "communityId")
    if len({row["id"] for row in rows}) != len(rows) or len({row["communityId"] for row in rows}) != 1:
        raise PermissionDenied("The Projects connection contains inconsistent team resources.")
    return rows, owner


def _query(principal, resource, owner, filters, scope=PROJECTS_READ_SCOPE):
    value = relay.request(
        "/query",
        owner=owner,
        scope=scope,
        grant_id=principal.grant["id"],
        channel_ids=[resource["id"]],
        community_id=resource["communityId"],
        payload=filters,
    )
    if not isinstance(value, list) or len(value) > 400:
        raise ValidationError("The native Projects relay returned an invalid response.")
    result = []
    for event in value:
        tags = event.get("tags", []) if isinstance(event, dict) else []
        if (
            not isinstance(event, dict)
            or event.get("kind") not in relay.PROJECT_READ_KINDS
            or ["h", resource["id"]] not in tags
        ):
            raise PermissionDenied("The native Projects relay returned an out-of-scope event.")
        result.append(event)
    return result


def _latest_by_d(events):
    latest = {}
    for event in events:
        d_tag = _tag_value(event, "d") or event.get("id")
        prev = latest.get(d_tag)
        if prev is None or (event.get("created_at", 0), event.get("id", "")) > (prev.get("created_at", 0), prev.get("id", "")):
            latest[d_tag] = event
    return latest


def _query_all(principal, resource, owner, base_filter, *, scope=PROJECTS_READ_SCOPE, max_pages=10):
    """Fetch bounded 100-event pages using until pagination so teams with >100 items aren't truncated."""
    seen_ids = set()
    events = []
    until = None
    for _ in range(max_pages):
        flt = {**base_filter, "limit": 100}
        if until is not None:
            flt["until"] = until
        page = _query(principal, resource, owner, [flt], scope=scope)
        if not page:
            break
        added = 0
        oldest = None
        for ev in page:
            ev_id = ev.get("id")
            if ev_id not in seen_ids:
                seen_ids.add(ev_id)
                events.append(ev)
                added += 1
            ts = ev.get("created_at")
            if isinstance(ts, int) and (oldest is None or ts < oldest):
                oldest = ts
        if len(page) < 100 or added == 0 or oldest is None or oldest <= 0:
            break
        until = oldest - 1
    return events


def _team_state(principal, resource, owner, scope=PROJECTS_READ_SCOPE):
    events = _query(
        principal,
        resource,
        owner,
        [{"kinds": [KIND_TEAM_STATE], "#h": [resource["id"]], "#d": [resource["id"]], "limit": 5}],
        scope=scope,
    )
    if not events:
        raise ValidationError("This Projects team has not been initialised yet.")
    latest = max(events, key=lambda ev: (ev.get("created_at", 0), ev.get("id", "")))
    data = _parse_json_content(latest)
    data.setdefault("teamId", resource["id"])
    return data


def _item_event_by_id(principal, resource, owner, item_id, *, scope=PROJECTS_READ_SCOPE):
    events = _query(
        principal,
        resource,
        owner,
        [{"kinds": [KIND_ITEM_STATE], "#h": [resource["id"]], "#d": [item_id], "limit": 5}],
        scope=scope,
    )
    if not events:
        raise ValidationError("Work item not found in this team.")
    return max(events, key=lambda ev: (ev.get("created_at", 0), ev.get("id", "")))


def _resolve_state_id(team_state, *, state_id=None, state_name=None):
    if state_id and state_name:
        raise ValidationError("Provide either stateId or stateName, not both.")
    if state_id:
        uid = _uuid(state_id, "stateId")
        if not any(row.get("id") == uid for row in team_state.get("states", [])):
            raise ValidationError("Unknown workflow stateId for this team.")
        return uid
    if state_name:
        needle = state_name.strip().casefold()
        matches = [row for row in team_state.get("states", []) if str(row.get("name", "")).strip().casefold() == needle]
        if len(matches) != 1:
            raise ValidationError(f"Workflow state '{state_name}' did not match a unique state in this team.")
        return matches[0]["id"]
    return None


def _submit_tracker(principal, resource, owner, *, scope, kind, content, request_id, extra_tags=None, append_attribution=False, digest_payload=None):
    digest = hashlib.sha256(
        json.dumps(digest_payload if digest_payload is not None else {"kind": kind, "content": content, "tags": extra_tags}, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    receipt_key = key("projects-write", f"{principal.grant['id']}:{request_id}")
    with lock("projects-write", receipt_key):
        principal = valid_grant(principal.grant["id"], scope=scope)
        current_resources, current_owner = _resources(principal)
        if current_owner != owner or resource not in current_resources:
            raise PermissionDenied("The Projects identity changed.")
        receipt = cache.get(receipt_key)
        if receipt and receipt["hash"] != digest:
            raise ValidationError("This requestId was already used for a different Projects write.")
        if receipt:
            # Recheck live relay/team ACL before replaying an accepted receipt
            # and refuse stale unconfirmed retries after 120 seconds.
            _team_state(principal, resource, owner, scope=scope)
            if receipt.get("accepted"):
                return {**receipt["result"], "replayed": True}
            if receipt["event"]["created_at"] < time.time() - 120:
                raise ValidationError(
                    "This Projects write needs reconciliation in MLAI Chat. Keep the same requestId; do not resend as a new change."
                )
            event = receipt["event"]
        else:
            event = relay.signed_tracker_event(
                principal.grant["id"],
                kind=kind,
                content=content,
                team_id=resource["id"],
                request_id=request_id,
                owner=owner,
                client_name=principal.grant.get("clientName"),
                extra_tags=extra_tags,
                append_attribution=append_attribution,
            )
            receipt = {"hash": digest, "event": event, "accepted": False, "result": {}}
            cache.set(receipt_key, receipt, timeout=max(1, int(principal.grant["expiresAt"] - time.time())))
        response = relay.request(
            "/events",
            owner=owner,
            actor=event["pubkey"],
            scope=scope,
            grant_id=principal.grant["id"],
            channel_ids=[resource["id"]],
            community_id=resource["communityId"],
            payload=event,
        )
        if not isinstance(response, dict) or response.get("event_id") != event["id"] or response.get("accepted") is not True:
            detail = response.get("message") if isinstance(response, dict) else None
            raise ValidationError(detail or "Projects write could not be confirmed. Retry using the same requestId.")
        result = {
            "eventId": event["id"],
            "teamId": resource["id"],
            "accepted": True,
            "message": response.get("message", ""),
        }
        receipt["accepted"] = True
        receipt["result"] = result
        cache.set(receipt_key, receipt, timeout=max(1, int(principal.grant["expiresAt"] - time.time())))
        return {**result, "replayed": False}


def _apply_catalog_ops(existing_rows, operations, field_label, *, grant_id, request_id):
    rows = [dict(row) for row in existing_rows]
    by_id = {row["id"]: row for row in rows if isinstance(row, dict) and row.get("id")}
    added_ids = []
    updated_ids = []
    for index, op in enumerate(operations):
        action = op["action"]
        if action == "add":
            name = str(op.get("name") or "").strip()
            if not name or len(name.encode()) > 256:
                raise ValidationError(f"Provide a valid {field_label} name (1-256 bytes).")
            entry_id = (
                _uuid(op["id"], "id")
                if op.get("id")
                else str(uuid.uuid5(uuid.NAMESPACE_URL, f"mlai-mcp-{field_label}:{grant_id}:{request_id}:{index}"))
            )
            if entry_id in by_id:
                raise ValidationError(f"A {field_label} with id {entry_id} already exists.")
            color = op.get("color")
            if color is not None and not HEX_COLOR_RE.fullmatch(color):
                raise ValidationError("Use a #RRGGBB hex colour or null.")
            project_id = _uuid(op["projectId"], "projectId") if op.get("projectId") else None
            entry = {
                "id": entry_id,
                "name": name,
                "color": color,
                "project": project_id,
                "archived": bool(op.get("archived", False)),
            }
            rows.append(entry)
            by_id[entry_id] = entry
            added_ids.append(entry_id)
        elif action in {"update", "archive"}:
            entry_id = _uuid(op.get("id"), "id")
            entry = by_id.get(entry_id)
            if entry is None:
                raise ValidationError(f"Unknown {field_label} id {entry_id}.")
            if "projectId" in op and op["projectId"] != entry.get("project"):
                raise ValidationError(f"Changing an existing {field_label}'s owning project is not permitted by NIP-WT.")
            if action == "archive":
                entry["archived"] = True
            else:
                if "name" in op:
                    name = str(op["name"] or "").strip()
                    if not name or len(name.encode()) > 256:
                        raise ValidationError(f"Provide a valid {field_label} name (1-256 bytes).")
                    entry["name"] = name
                if "color" in op:
                    color = op["color"]
                    if color is not None and not HEX_COLOR_RE.fullmatch(color):
                        raise ValidationError("Use a #RRGGBB hex colour or null.")
                    entry["color"] = color
                if "archived" in op:
                    entry["archived"] = bool(op["archived"])
            updated_ids.append(entry_id)
        else:
            raise ValidationError("Unsupported catalog operation.")
    if len(rows) > 1000:
        raise ValidationError(f"At most 1,000 {field_label}s are allowed per team.")
    return rows, added_ids, updated_ids


def _call_tool(principal, name, arguments):
    if not projects_mcp_enabled():
        raise ValidationError("MLAI Projects MCP access is currently disabled by an administrator.")
    tool = next((item for item in TOOLS if item["name"] == name), None)
    if not tool or not isinstance(arguments, dict):
        raise ValidationError("Choose a supported MLAI Projects tool.")
    schema = tool["inputSchema"]
    if set(arguments) - schema["properties"].keys() or set(schema["required"]) - arguments.keys():
        raise ValidationError("Provide only supported arguments for this Projects tool.")
    scope = TOOL_SCOPES[name]
    principal = valid_grant(principal.grant["id"], scope=scope)
    resources, owner = _resources(principal)

    if name == "list_project_teams":
        session, _ = relay.session_for(principal)
        live = {item["id"]: item for item in relay.consent_project_teams(principal.user, session)}
        return {
            "teams": [
                {
                    "id": row["id"],
                    "name": live[row["id"]]["name"],
                    "visibility": live[row["id"]]["visibility"],
                    "role": live[row["id"]]["role"],
                }
                for row in resources
                if row["id"] in live
            ]
        }

    team_id = _uuid(arguments["teamId"], "teamId")
    resource = next((item for item in resources if item["id"] == team_id), None)
    if resource is None:
        raise PermissionDenied("This agent has not been authorised for that Projects team.")

    if name == "get_project_team":
        return {"team": _team_state(principal, resource, owner)}

    if name == "list_projects":
        include_archived = bool(arguments.get("includeArchived", False))
        events = _query_all(principal, resource, owner, {"kinds": [KIND_PROJECT_STATE], "#h": [team_id]})
        projects = []
        for event in _latest_by_d(events).values():
            data = _parse_json_content(event)
            if not include_archived and data.get("archived_at"):
                continue
            projects.append(data)
        projects.sort(key=lambda row: str(row.get("name", "")).casefold())
        return {"teamId": team_id, "projects": projects}

    if name == "list_project_items":
        limit = arguments.get("limit", 50)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValidationError("Use a limit between 1 and 200.")
        include_archived = bool(arguments.get("includeArchived", False))
        project_id = _uuid(arguments["projectId"], "projectId") if "projectId" in arguments else None
        module_id = _uuid(arguments["moduleId"], "moduleId") if "moduleId" in arguments else None
        label_id = _uuid(arguments["labelId"], "labelId") if "labelId" in arguments else None
        state_id = _uuid(arguments["stateId"], "stateId") if "stateId" in arguments else None
        flt = {"kinds": [KIND_ITEM_STATE], "#h": [team_id]}
        if "search" in arguments:
            q = str(arguments["search"]).strip()
            if not q or len(q) > 200:
                raise ValidationError("Use a search query between 1 and 200 characters.")
            flt["search"] = q
        events = _query_all(principal, resource, owner, flt)
        items = []
        for event in _latest_by_d(events).values():
            data = _parse_json_content(event)
            if data.get("deleted_at"):
                continue
            if not include_archived and data.get("archived_at"):
                continue
            if project_id and data.get("project") != project_id:
                continue
            if module_id and module_id not in (data.get("modules") or []):
                continue
            if label_id and label_id not in (data.get("labels") or []):
                continue
            if state_id and data.get("state") != state_id:
                continue
            items.append(data)
        items.sort(key=lambda row: (row.get("updated_at") or row.get("created_at") or 0), reverse=True)
        return {"teamId": team_id, "items": items[:limit], "total": len(items)}

    if name == "get_project_item":
        needle = str(arguments["item"]).strip()
        try:
            item_uuid = str(UUID(needle))
            item_event = _item_event_by_id(principal, resource, owner, item_uuid)
            data = _parse_json_content(item_event)
            root_id = _tag_value(item_event, "root")
            if root_id:
                data["root"] = root_id
            return {"teamId": team_id, "item": data}
        except ValueError:
            events = _query_all(principal, resource, owner, {"kinds": [KIND_ITEM_STATE], "#h": [team_id]})
        for event in _latest_by_d(events).values():
            data = _parse_json_content(event)
            if (
                str(data.get("id", "")).casefold() == needle.casefold()
                or str(data.get("key", "")).casefold() == needle.casefold()
                or needle.casefold() in [str(a).casefold() for a in (data.get("aliases") or [])]
            ):
                root_id = _tag_value(event, "root")
                if root_id:
                    data["root"] = root_id
                return {"teamId": team_id, "item": data}
        raise ValidationError("Work item not found in this team.")

    if name == "list_project_item_comments":
        item_id = _uuid(arguments["itemId"], "itemId")
        limit = arguments.get("limit", 50)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValidationError("Use a limit between 1 and 100.")
        item_event = _item_event_by_id(principal, resource, owner, item_id)
        root_event_id = _tag_value(item_event, "root")
        if not root_event_id or not re.fullmatch(r"[0-9a-f]{64}", str(root_event_id)):
            return {"teamId": team_id, "itemId": item_id, "comments": []}
        comments = _query(principal, resource, owner, [{"kinds": [KIND_COMMENT], "#h": [team_id], "#e": [root_event_id], "limit": limit}])
        return {
            "teamId": team_id,
            "itemId": item_id,
            "comments": [
                {field: ev[field] for field in ("id", "pubkey", "created_at", "content", "tags") if field in ev}
                for ev in comments
            ],
        }

    request_id = _uuid(arguments["requestId"], "requestId")

    if name == "create_project_item":
        title = str(arguments["title"]).strip()
        if not title or len(title) > 500:
            raise ValidationError("Title must be between 1 and 500 characters.")
        team_state = _team_state(principal, resource, owner, scope=PROJECTS_WRITE_SCOPE)
        item_id = _uuid(arguments["itemId"], "itemId") if "itemId" in arguments else str(uuid.uuid5(uuid.NAMESPACE_URL, f"mlai-mcp-item:{principal.grant['id']}:{request_id}"))
        payload = {"id": item_id, "title": title}
        if "description" in arguments:
            payload["description"] = arguments["description"]
        if "projectId" in arguments:
            payload["project"] = _uuid(arguments["projectId"], "projectId")
        resolved_state = _resolve_state_id(team_state, state_id=arguments.get("stateId"), state_name=arguments.get("stateName"))
        if resolved_state:
            payload["state"] = resolved_state
        if "priority" in arguments:
            payload["priority"] = arguments["priority"]
        if "size" in arguments:
            if arguments["size"] not in VALID_SIZES:
                raise ValidationError("Use a valid size (XS, S, M, L, XL).")
            payload["size"] = arguments["size"]
        if "dueDate" in arguments:
            if not ISO_DATE_RE.fullmatch(arguments["dueDate"]):
                raise ValidationError("Use YYYY-MM-DD for dueDate.")
            payload["due_date"] = arguments["dueDate"]
        if "moduleIds" in arguments:
            payload["modules"] = _uuid_list(arguments["moduleIds"], "moduleIds")
        if "labelIds" in arguments:
            payload["labels"] = _uuid_list(arguments["labelIds"], "labelIds")
        result = _submit_tracker(
            principal,
            resource,
            owner,
            scope=PROJECTS_WRITE_SCOPE,
            kind=KIND_ITEM_CREATE,
            content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            request_id=request_id,
            digest_payload=arguments,
        )
        return {**result, "itemId": item_id}

    if name == "update_project_item":
        item_id = _uuid(arguments["itemId"], "itemId")
        base_version = arguments["baseVersion"]
        if isinstance(base_version, bool) or not isinstance(base_version, int) or base_version < 1:
            raise ValidationError("Provide a positive integer baseVersion.")
        patch = {}
        if "title" in arguments:
            title = str(arguments["title"]).strip()
            if not title or len(title) > 500:
                raise ValidationError("Title must be between 1 and 500 characters.")
            patch["title"] = title
        if "description" in arguments:
            patch["description"] = arguments["description"]
        if "projectId" in arguments:
            patch["project"] = _uuid(arguments["projectId"], "projectId") if arguments["projectId"] is not None else None
        if "stateId" in arguments or "stateName" in arguments:
            team_state = _team_state(principal, resource, owner, scope=PROJECTS_WRITE_SCOPE)
            patch["state"] = _resolve_state_id(team_state, state_id=arguments.get("stateId"), state_name=arguments.get("stateName"))
        if "priority" in arguments:
            patch["priority"] = arguments["priority"]
        if "size" in arguments:
            if arguments["size"] is not None and arguments["size"] not in VALID_SIZES:
                raise ValidationError("Use a valid size (XS, S, M, L, XL) or null.")
            patch["size"] = arguments["size"]
        if "dueDate" in arguments:
            if arguments["dueDate"] is not None and not ISO_DATE_RE.fullmatch(str(arguments["dueDate"])):
                raise ValidationError("Use YYYY-MM-DD or null for dueDate.")
            patch["due_date"] = arguments["dueDate"]
        if "moduleIds" in arguments:
            patch["modules"] = _uuid_list(arguments["moduleIds"], "moduleIds")
        if "labelIds" in arguments:
            patch["labels"] = _uuid_list(arguments["labelIds"], "labelIds")
        if "archived" in arguments:
            patch["archived"] = bool(arguments["archived"])
        if "deleted" in arguments:
            patch["deleted"] = bool(arguments["deleted"])
        if not patch:
            raise ValidationError("Provide at least one field to update.")
        result = _submit_tracker(
            principal,
            resource,
            owner,
            scope=PROJECTS_WRITE_SCOPE,
            kind=KIND_ITEM_EDIT,
            content=json.dumps(patch, ensure_ascii=False, separators=(",", ":")),
            request_id=request_id,
            extra_tags=[["item", item_id], ["base", str(base_version)]],
            digest_payload=arguments,
        )
        return {**result, "itemId": item_id}

    if name == "link_project_item":
        item_id = _uuid(arguments["itemId"], "itemId")
        patch = {}
        if "addLinks" in arguments:
            links = []
            for row in arguments["addLinks"]:
                url = str(row.get("url") or "").strip()
                if not url.startswith("https://") or len(url) > 2048:
                    raise ValidationError("Links must use https:// URLs up to 2,048 characters.")
                entry = {"url": url}
                if row.get("title"):
                    entry["title"] = str(row["title"]).strip()[:256]
                links.append(entry)
            patch["add_links"] = links
        if "removeLinks" in arguments:
            patch["remove_links"] = [str(u).strip() for u in arguments["removeLinks"]]
        for src, dst in (("addRelations", "add_relations"), ("removeRelations", "remove_relations")):
            if src in arguments:
                rels = []
                for row in arguments[src]:
                    if row.get("type") not in VALID_RELATION_TYPES:
                        raise ValidationError("Use blocks, related or duplicate_of for relation type.")
                    rels.append({"type": row["type"], "item": _uuid(row.get("item"), "item")})
                patch[dst] = rels
        if not patch:
            raise ValidationError("Provide at least one link or relation change.")
        result = _submit_tracker(
            principal,
            resource,
            owner,
            scope=PROJECTS_WRITE_SCOPE,
            kind=KIND_ITEM_LINKS,
            content=json.dumps(patch, ensure_ascii=False, separators=(",", ":")),
            request_id=request_id,
            extra_tags=[["item", item_id]],
            digest_payload=arguments,
        )
        return {**result, "itemId": item_id}

    if name == "comment_project_item":
        item_id = _uuid(arguments["itemId"], "itemId")
        body = str(arguments["body"])
        if not body.strip() or len(body) > 20000:
            raise ValidationError("Comment body must be between 1 and 20,000 characters.")
        item_event = _item_event_by_id(principal, resource, owner, item_id, scope=PROJECTS_WRITE_SCOPE)
        root_event_id = _tag_value(item_event, "root")
        relay_pubkey = item_event.get("pubkey")
        if not root_event_id or not re.fullmatch(r"[0-9a-f]{64}", str(root_event_id)):
            raise ValidationError("This work item cannot accept comments right now.")
        extra_tags = [["e", root_event_id, "", "root"]]
        if isinstance(relay_pubkey, str) and re.fullmatch(r"[0-9a-f]{64}", relay_pubkey):
            extra_tags.append(["a", f"{KIND_ITEM_STATE}:{relay_pubkey}:{item_id}"])
        result = _submit_tracker(
            principal,
            resource,
            owner,
            scope=PROJECTS_WRITE_SCOPE,
            kind=KIND_COMMENT,
            content=body,
            request_id=request_id,
            extra_tags=extra_tags,
            append_attribution=True,
            digest_payload=arguments,
        )
        return {**result, "itemId": item_id}

    if name in {"manage_project_modules", "manage_project_labels"}:
        catalog_key = "modules" if name == "manage_project_modules" else "labels"
        singular = "module" if catalog_key == "modules" else "label"
        team_state = _team_state(principal, resource, owner, scope=PROJECTS_ADMIN_SCOPE)
        version = team_state.get("version")
        if not isinstance(version, int) or version < 1:
            raise ValidationError("Team version is unavailable; refresh and try again.")
        next_rows, added_ids, updated_ids = _apply_catalog_ops(
            team_state.get(catalog_key) or [],
            arguments["operations"],
            singular,
            grant_id=principal.grant["id"],
            request_id=request_id,
        )
        result = _submit_tracker(
            principal,
            resource,
            owner,
            scope=PROJECTS_ADMIN_SCOPE,
            kind=KIND_TEAM_SET,
            content=json.dumps({catalog_key: next_rows}, ensure_ascii=False, separators=(",", ":")),
            request_id=request_id,
            extra_tags=[["base", str(version)]],
            digest_payload=arguments,
        )
        return {**result, catalog_key: next_rows, "addedIds": added_ids, "updatedIds": updated_ids}

    if name == "create_or_update_project":
        creating = "baseVersion" not in arguments
        if not creating:
            base_version = arguments["baseVersion"]
            if isinstance(base_version, bool) or not isinstance(base_version, int) or base_version < 1:
                raise ValidationError("Provide a positive integer baseVersion.")
            if "projectId" not in arguments:
                raise ValidationError("Updating a project requires projectId.")
        project_id = (
            _uuid(arguments["projectId"], "projectId")
            if "projectId" in arguments
            else str(uuid.uuid5(uuid.NAMESPACE_URL, f"mlai-mcp-project:{principal.grant['id']}:{request_id}"))
        )
        patch = {"id": project_id}
        if creating:
            name_val = str(arguments.get("name") or "").strip()
            if not name_val or len(name_val.encode()) > 256:
                raise ValidationError("Creating a project requires a name (1-256 bytes).")
            patch["name"] = name_val
        elif "name" in arguments:
            name_val = str(arguments["name"]).strip()
            if not name_val or len(name_val.encode()) > 256:
                raise ValidationError("Project name must be 1-256 bytes.")
            patch["name"] = name_val
        if "description" in arguments:
            patch["description"] = arguments["description"]
        if "status" in arguments:
            if arguments["status"] not in VALID_PROJECT_STATUSES:
                raise ValidationError("Provide a valid project status.")
            patch["status"] = arguments["status"]
        if "targetDate" in arguments:
            if arguments["targetDate"] is not None and not ISO_DATE_RE.fullmatch(str(arguments["targetDate"])):
                raise ValidationError("Use YYYY-MM-DD or null for targetDate.")
            patch["target_date"] = arguments["targetDate"]
        if "archived" in arguments:
            patch["archived"] = bool(arguments["archived"])
        if not creating and len(patch) == 1:
            raise ValidationError("Provide at least one project field to update.")
        extra_tags = [] if creating else [["base", str(arguments["baseVersion"])]]
        result = _submit_tracker(
            principal,
            resource,
            owner,
            scope=PROJECTS_ADMIN_SCOPE,
            kind=KIND_PROJECT_SET,
            content=json.dumps(patch, ensure_ascii=False, separators=(",", ":")),
            request_id=request_id,
            extra_tags=extra_tags,
            digest_payload=arguments,
        )
        return {**result, "projectId": project_id}

    raise ValidationError("Choose a supported MLAI Projects tool.")


@transaction.atomic
def call_tool(principal, name, arguments):
    """Serialize external I/O with account/device revocation's user-first lock."""
    get_user_model().objects.select_for_update().get(pk=principal.user.pk)
    return _call_tool(principal, name, arguments)


consent_teams = relay.consent_project_teams
validate_team_selection = relay.validate_project_team_selection
