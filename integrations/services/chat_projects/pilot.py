"""Local operator adapter; deliberately outside the production Linear and OAuth request paths."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from datetime import date
from pathlib import Path
from uuid import UUID, uuid5

from .binding import Binding, References, ReviewRequired, decoded, encoded, private_file, require, uuid
from .consumers import bind_studio_rows, managed_rooms, project_preview
from .relay import Relay
from .snapshot import read_snapshot, replay


def write_private(path, data):
    """Create a new owner-only file. Never overwrite a previous request or checkpoint."""
    path = Path(path)
    info = path.parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "Write only into a private 0700 directory.")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded(data))
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)


def _validated_fields(fields, snapshot, project_id):
    require(isinstance(fields, dict) and fields and fields.keys() <= {
        "title", "description", "priority", "state", "due_date", "size",
    }, "Unsupported Projects write.")
    if "title" in fields:
        title = fields["title"]
        require(isinstance(title, str) and title.strip() and len(title.encode()) <= 512)
    if fields.get("description") is not None:
        require(isinstance(fields["description"], str) and len(fields["description"].encode()) <= 131072)
    if "priority" in fields:
        require(type(fields["priority"]) is int and 0 <= fields["priority"] <= 4)
    if fields.get("due_date") is not None:
        try:
            require(date.fromisoformat(fields["due_date"]).isoformat() == fields["due_date"])
        except (ValueError, TypeError):
            raise ReviewRequired("Invalid due date.") from None
    if "size" in fields:
        require(snapshot.team["sizes_enabled"] and fields["size"] in (None, "XS", "S", "M", "L", "XL"))
    if "state" in fields:
        require(uuid(fields["state"]) in [state["id"] for state in snapshot.team["states"]])
    require(snapshot.projects.get(project_id, {}).get("archived_at", True) is None)
    return dict(sorted(fields.items()))


class Pilot:
    """Callers are local operators. Explicit local authorization is rechecked on every invocation."""

    def __init__(self, *, organization, actor, binding_path, key_path, refs_path):
        self.organization = organization
        self.actor = actor
        self.binding_path = Path(binding_path)
        self.binding = Binding.load(self.binding_path)
        self._check("read")
        self.refs = References(self.binding, private_file(refs_path, 64 * 1024 * 1024))
        self.refs.check()
        self.relay = Relay(self.binding, self.binding.signing_key(key_path))

    def _check(self, scope):
        require(Binding.load(self.binding_path) == self.binding, "Trial binding changed. Reauthorize.")
        self.binding.check(self.organization, self.actor, scope)

    def _read(self, scope):
        self._check(scope)
        result = read_snapshot(self.relay, self.refs)
        self._check(scope)
        return result

    def inventory(self):
        snapshot = self._read("read")
        return {
            "references": self.refs.check(), "projects": len(snapshot.projects),
            "cycles": len(snapshot.cycles), "items": len(snapshot.items),
            "updates": len(snapshot.updates), "changes": len(snapshot.changes),
        }

    def preview(self, scope, source, external_id, *, start=None, end=None, month_end=None):
        require(scope in ("studio", "memory", "pulse", "roo"))
        snapshot = self._read(scope)
        project_id = snapshot.project(source, external_id)["id"]
        result = project_preview(snapshot, project_id, scope, start=start, end=end)
        if month_end is not None:
            require(scope == "studio" and isinstance(month_end, dict))
            result["month_end"] = bind_studio_rows(snapshot, project_id,
                                                   month_end.get("hours"), month_end.get("linear_ids"))
        return result

    def rooms(self, data, pin):
        self._check("rooms")
        require(hashlib.sha256(data).hexdigest() == pin, "Discussion binding export changed.")
        return managed_rooms(self._read("rooms"), self.binding.community_id, decoded(data))

    def replay(self, previous=None):
        return replay(self.binding, self._read("replay"), previous)

    def write(self, request):
        """Submit once. Uncertain writes require a fresh signed read and cannot be blindly retried."""
        self._check("write")
        require(os.environ.get("MLAI_CHAT_PROJECTS_TRIAL_WRITES") == "1", "Trial writes disabled.")
        create = {"request_id", "source", "project_id", "fields"}
        edit = create | {"item_id", "base"}
        require(isinstance(request, dict) and request.keys() in (create, edit))
        request_id = uuid(request["request_id"])
        source = request["source"]
        require(source in ("plane", "linear"))
        snapshot = self._read("write")
        project_id = snapshot.project(source, request["project_id"])["id"]
        fields = _validated_fields(request["fields"], snapshot, project_id)
        identity = [self.binding.community_id, self.binding.channel_id, self.organization, self.actor,
                    self.binding.relay, self.binding.device, request_id]
        token = hashlib.sha256(encoded(identity)).hexdigest()
        receipt_path = self.binding_path.parent / f"projects-{token}.json"
        fingerprint = hashlib.sha256(encoded([
            self.binding.refs_sha256, source, request["project_id"], request.get("item_id"), request.get("base"), fields,
        ])).hexdigest()
        if receipt_path.exists():
            receipt = decoded(private_file(receipt_path))
            require(isinstance(receipt, dict) and receipt.get("fingerprint") == fingerprint,
                    "Changed request. Review the existing receipt.")
            return self._confirmed(snapshot, receipt)

        if request.keys() == edit:
            item = snapshot.current_item(request["item_id"])
            item_id, base = item["id"], request["base"]
            require(item["project"] == project_id and type(base) is int and item["version"] == base,
                    "Stale or unbound item. Review before editing.")
            require(any(item.get(name) != value for name, value in fields.items()), "No changes.")
            # Include the reviewed project so a concurrent move conflicts at the relay.
            kind, tags = 44003, [["item", item_id], ["base", str(base)]]
            body = {**fields, "project": project_id}
        else:
            require("title" in fields)
            item_id = str(uuid5(UUID(self.binding.channel_id), token))
            require(item_id not in snapshot.items, "A previous create requires review.")
            kind, tags = 44002, []
            body = {**fields, "id": item_id, "project": project_id}
        command = self.relay.command(kind, tags, body, int(time.time()))
        receipt = {"fingerprint": fingerprint, "item_id": item_id, "command": command["id"]}
        try:
            write_private(receipt_path, receipt)
        except FileExistsError:
            raise ReviewRequired("Concurrent trial request. Check the receipt.") from None
        self._check("write")
        self.relay.publish(command)
        return self._confirmed(self._read("write"), receipt)

    def _confirmed(self, snapshot, receipt):
        matches = [row for row in snapshot.changes
                   if row["command"] == receipt.get("command") and row["item_id"] == receipt.get("item_id")
                   and row["source"] == "chat" and row["actor"] == self.binding.device]
        require(len(matches) == 1, "Unconfirmed command. Inspect the signed history before retrying.")
        return {"command": receipt["command"], "item_id": receipt["item_id"], "version": matches[0]["version"]}
