"""Private parity views. No OAuth connector, memory indexing, Slack delivery or ledger writes."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone

from .binding import require, uuid


def _timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _refs(snapshot, entity, native):
    return [{"source": source, "id": external} for source, external in snapshot.refs.originals(entity, native)]


def _issue(snapshot, item):
    states = {state["id"]: state for state in snapshot.team["states"]}
    labels = {label["id"]: label for label in snapshot.team.get("labels", [])}
    state = states.get(item["state"])
    require(state and all(key in labels for key in item.get("labels", [])), "Unknown state or label.")
    return {
        "id": item["id"], "identifier": item["key"], "title": item["title"],
        "description": item["description"], "version": item["version"],
        "priority": item["priority"], "state": {key: state[key] for key in ("id", "name", "type")},
        "dueDate": item["due_date"], "updatedAt": _timestamp(item["updated_at"]),
        "labels": [labels[key]["name"] for key in item.get("labels", [])],
        "size": item["size"], "aliases": item.get("aliases", []),
        "references": _refs(snapshot, "item", item["id"]),
    }


def project_preview(snapshot, project_id, consumer, *, start=None, end=None):
    """Build review-only records from a selected project. No file URLs, profiles or Chat messages."""
    project = snapshot.projects.get(uuid(project_id))
    require(project and project["archived_at"] is None, "Project unavailable.")
    issues = snapshot.project_items(project_id)
    if consumer == "pulse":
        require(type(start) is int and type(end) is int and start < end, "Supply a half-open UTC interval.")
        issues = [item for item in issues if start <= item["updated_at"] < end]
    rows = [_issue(snapshot, item) for item in issues]
    group = {
        "id": project_id, "name": project["name"], "references": _refs(snapshot, "project", project_id),
    }
    if consumer == "roo":
        return {
            "list": {"team_id": snapshot.team["id"], "project": group},
            "issues": [{**row, "project": group} for row in rows],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        }
    if consumer == "pulse":
        updates = [update for update in snapshot.updates if update["project_id"] == project_id
                   and start <= update["published"] < end]
        return {
            "project": group, "has_period_activity": bool(rows or updates),
            "issues": [{
                "issue_id": f"projects:item:{row['id']}", "identifier": row["identifier"],
                "references": row["references"], "title": row["title"],
                "description": (row["description"] or "")[:1000],
                "state_name": row["state"]["name"], "state_type": row["state"]["type"],
                "priority": row["priority"], "due_date": row["dueDate"],
                "updated_at": row["updatedAt"], "labels": row["labels"],
            } for row in rows],
            "updates": [{
                "update_id": f"projects:update:{item['event_id']}",
                "source": item["source"], "external_id": item.get("external_id"),
                "body": item["body"][:1800], "health": item["health"],
                "updated_at": _timestamp(item["published"]),
            } for item in updates],
        }
    if consumer == "memory":
        return {
            "project": group, "indexable": False, "private": True,
            "records": [{
                "external_id": f"projects:item:{row['id']}", "source_scope_id": project_id,
                "version": row["version"], "references": row["references"],
                "text": f"{row['identifier']} — {row['title']}\n{row['description'] or ''}"[:8000],
            } for row in rows],
        }
    require(consumer == "studio")
    return {
        "project": group,
        "issues": [{
            "id": row["id"], "identifier": row["identifier"], "references": row["references"],
            "size": row["size"], "labels": row["labels"], "state": row["state"],
            "updated_at": row["updatedAt"],
        } for row in rows],
    }


def bind_studio_rows(snapshot, project_id, hours, linear_ids):
    """Validate reviewed month-end evidence bindings, preserving rows and units verbatim.

    The independent as-of verifier still checks the historical assignment, time and invoice evidence.
    A current project, estimate or size is never proof of historical hours.
    """
    require(isinstance(hours, list) and hours and isinstance(linear_ids, dict))
    seen, items = set(), set()
    for row in hours:
        require(isinstance(row, dict) and {
            "id", "submission_source", "project_id", "builder_id", "work_start", "work_end",
            "hour_units", "evidence_ids", "date_basis", "description", "allocation_note", "invoice_id",
        } <= row.keys())
        key = row["id"]
        require(isinstance(key, str) and key and key not in seen
                and type(row["hour_units"]) is int and row["hour_units"] > 0)
        seen.add(key)
        require(snapshot.refs.resolve("linear", "project", row["project_id"]) == project_id)
        if row["submission_source"] == "linear":
            item_id = snapshot.refs.resolve("linear", "item", linear_ids.get(key))
            require(item_id in snapshot.items and item_id not in items, "Duplicate or missing Studio item.")
            items.add(item_id)
        else:
            require(row["submission_source"] in ("invoice", "reviewed") and key not in linear_ids)
    require(len(linear_ids) == len(items), "Unbound Studio references.")
    return {"trial_hours": deepcopy(hours), "linear_ids": dict(linear_ids)}


def managed_rooms(snapshot, community, rows):
    """Check reviewed ManagedReference to ManagedRoom joins without adopting, posting or provisioning."""
    require(isinstance(rows, list) and rows, "No reviewed discussion bindings.")
    projects, entities, channels, sources = {}, {}, {}, {}
    for row in rows:
        require(isinstance(row, dict) and row.keys() == {
            "community", "provider", "scope", "external_id", "entity_id", "channel_id", "visibility",
        })
        require(row["community"] == community and row["visibility"] == "private",
                "Discussion privacy or community requires review.")
        provider, workspace = row["provider"], uuid(row["scope"])
        require(provider in ("linear", "plane") and sources.setdefault(provider, workspace) == workspace,
                "Multiple provider workspaces require separate reviews.")
        project = snapshot.project(provider, row["external_id"])
        entity, channel = uuid(row["entity_id"]), uuid(row["channel_id"])
        require(project["archived_at"] is None and channel != snapshot.team["id"]
                and entities.setdefault(entity, project["id"]) == project["id"]
                and channels.setdefault(channel, entity) == entity,
                "Ambiguous managed discussion. Review required.")
        prior = projects.setdefault(project["id"], {"entity_id": entity, "channel_id": channel, "refs": []})
        ref = {"source": provider, "id": row["external_id"]}
        require(prior["entity_id"] == entity and prior["channel_id"] == channel and ref not in prior["refs"],
                "Conflicting project discussion bindings.")
        prior["refs"].append(ref)
    return {"rooms": [{"project": key, **data} for key, data in sorted(projects.items())]}
