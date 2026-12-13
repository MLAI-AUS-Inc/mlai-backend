"""Validated team snapshots and deterministic replay of the relay's committed changes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256

from .binding import References, decoded, encoded, hex_id, require, uuid
from .relay import tag


@dataclass(frozen=True)
class Snapshot:
    team: dict
    projects: dict
    items: dict
    cycles: dict
    changes: tuple[dict, ...]
    updates: tuple[dict, ...]
    refs: References

    def project(self, source, external_id):
        native_id = self.refs.resolve(source, "project", external_id)
        require(native_id in self.projects, "Missing project. Review required.")
        return self.projects[native_id]

    def current_item(self, item_id):
        row = self.items.get(uuid(item_id))
        require(row and row["archived_at"] is None and row["deleted_at"] is None,
                "Item unavailable. Refresh and review.")
        return row

    def project_items(self, project_id):
        require(uuid(project_id) in self.projects)
        return sorted((item for item in self.items.values()
                       if item.get("project") == project_id and item["deleted_at"] is None
                       and item["archived_at"] is None), key=lambda x: (-x["updated_at"], x["id"]))


def _addressed(events, binding):
    records = {39100: {}, 39101: {}, 39102: {}, 39103: {}}
    for event in events:
        row = decoded(event["content"])
        require(isinstance(row, dict) and uuid(row.get("id")) == tag(event, "d")
                and type(row.get("version")) is int and row["version"] >= 1
                and tag(event, "v") == str(row["version"]))
        entries = records[event["kind"]]
        require(row["id"] not in entries, "Duplicate current project state. Review required.")
        if event["kind"] == 39102:
            row["root"] = hex_id(tag(event, "root"))
        entries[row["id"]] = row
    require(set(records[39100]) == {binding.channel_id}, "Missing team or access revoked.")
    return records


def _history(events, items):
    changes = []
    seen = defaultdict(set)
    for event in events:
        data = decoded(event["content"])
        item = items.get(uuid(tag(event, "item")))
        require(item and tag(event, "e") == item["root"] and isinstance(data, dict))
        version = data.get("version")
        require(type(version) is int and 0 <= version <= item["version"]
                and tag(event, "v") == str(version)
                and type(data.get("committed_at")) is int and isinstance(data.get("changes"), list))
        source = tag(event, "source")
        require(source in ("chat", "plane", "linear"))
        if version:
            require(version not in seen[item["id"]], "Conflicting item history.")
            seen[item["id"]].add(version)
        else:
            require(source != "chat")
        changes.append({
            "event_id": event["id"], "item_id": item["id"], "version": version,
            "committed_at": data["committed_at"], "source": source,
            "actor": hex_id(tag(event, "by")), "command": hex_id(data.get("command")),
            "external_id": uuid(tag(event, "external_id")) if source != "chat" else None,
            "changes": data["changes"],
        })
    for item in items.values():
        require(len(seen[item["id"]]) == item["version"], "Incomplete history. Refresh and review.")
    return tuple(sorted(changes, key=lambda row: (
        row["committed_at"], row["item_id"], row["version"], row["event_id"],
    )))


def _updates(events, projects, binding):
    updates = []
    for event in events:
        project = uuid(tag(event, "project"))
        health = tag(event, "health")
        require(project in projects and health in ("on_track", "at_risk", "off_track"))
        record = {
            "project_id": project, "health": health, "body": event["content"],
            "event_id": event["id"], "published": event["created_at"],
            "actor": event["pubkey"], "source": "chat",
        }
        if event["pubkey"] == binding.relay and tag(event, "source", optional=True) in ("plane", "linear"):
            published = tag(event, "published")
            require(published.isascii() and published.isdecimal() and len(published) <= 12)
            record.update(actor=hex_id(tag(event, "by")), published=int(published),
                          source=tag(event, "source"), external_id=uuid(tag(event, "external_id")))
        updates.append(record)
    return tuple(sorted(updates, key=lambda row: (-row["published"], row["event_id"])))


def read_snapshot(relay, refs):
    """Fence reads across pagination; missing history or concurrent change never counts as zero."""
    refs.check()
    kinds = (39100, 39101, 39102, 39103)
    events = list(relay.events(kinds))
    rows = _addressed(events, relay.binding)
    changes = _history(relay.events((44009,)), rows[39102])
    updates = _updates(relay.events((44007,)), rows[39101], relay.binding)
    require([event["id"] for event in events] == [event["id"] for event in relay.events(kinds)],
            "Projects changed during this read. Refresh and review.")
    return Snapshot(rows[39100][relay.binding.channel_id], rows[39101], rows[39102],
                    rows[39103], changes, updates, refs)


def replay(binding, snapshot, previous=None):
    """Return unconsumed changes and a proposed receipt. Persist only after successful processing.

    Re-read full history during the pilot to include backdated imports and same-second writes.
    No billing totals are inferred, and imported history is never sent as a command.
    """
    scope = sha256(encoded([binding.community_id, binding.channel_id, binding.device, binding.relay,
                            binding.organization, binding.actor, binding.refs_sha256])).hexdigest()
    seen = set()
    if previous is not None:
        require(isinstance(previous, dict) and previous.get("scope") == scope
                and isinstance(previous.get("events"), list), "Checkpoint scope mismatch.")
        seen = {hex_id(value) for value in previous["events"]}
        require(len(seen) == len(previous["events"]))
    current = {row["event_id"] for row in snapshot.changes}
    require(seen <= current, "Previously committed history is missing. Review required.")
    return {
        "changes": [
            {**row, "references": [
                {"source": source, "id": external}
                for source, external in snapshot.refs.originals("item", row["item_id"])
            ]}
            for row in snapshot.changes if row["event_id"] not in seen
        ],
        "checkpoint": {"scope": scope, "events": sorted(current)},
    }
