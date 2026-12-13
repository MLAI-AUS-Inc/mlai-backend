"""Fresh, signed owner reads and bounded native team admissions."""

from __future__ import annotations

import hashlib
import os

from .binding import decoded, encoded, hex_id, require
from .relay import sign, tag, verify
from .slack_review import ProjectReader

ORIGIN = "https://chat.mlai.au"


class OwnerRelay(ProjectReader):
    """One pinned relay. Mutations need separate confirmation of the exact Chat plan."""

    def _post(self, path, data):
        self.binding.check(self.binding.organization, self.binding.actor)
        require(path == "/query", "Only approved Chat actions may write.")
        return self._send(ORIGIN + path, data)

    def _group(self, kind):
        q = {"#d": [self.binding.channel_id], "kinds": [kind], "authors": [self.binding.relay], "limit": 2}
        rows = self._post("/query", [q])
        require(isinstance(rows, list) and len(rows) == 1, "Missing or ambiguous private group state.")
        verify(rows[0], self.binding, (kind,))
        return rows[0]["tags"]

    def roster(self):
        metadata = self._group(39000)
        require(
            ["private"] in metadata
            and ["closed"] in metadata
            and ["t", "tracker"] in metadata
            and not any(row[0] in ("public", "archived") for row in metadata),
            "Require an active private tracker team.",
        )
        members = {}
        for row in self._group(39002):
            if row[0] == "d":
                continue
            require(len(row) == 4 and row[0] == "p" and row[2] == "" and hex_id(row[1]) not in members)
            members[row[1]] = row[3]
        require(
            members.get(self.binding.device) in ("owner", "admin"), "Require an approved team administrator."
        )
        return members

    def _state(self, kind, key):
        event = self._one(kind, {"#d": [key]}, relay_only=True)
        data = decoded(event["content"])
        require(
            isinstance(data, dict)
            and data.get("id") == tag(event, "d") == key
            and type(data.get("version")) is int
            and tag(event, "v") == str(data["version"])
            and data.get("archived_at") is None
            and data.get("deleted_at") is None,
            "Wrong project, version, or inactive team.",
        )
        return data

    def check(self, approval):
        """Re-read the project, scoping and actual device membership before each Slack change."""
        super().check(approval)
        require(self._state(39100, self.binding.channel_id).get("project_scoped") is True)
        members = self.roster()
        for device in self.binding.people:
            self._current(device, members.get(device))

    def _current(self, key, role):
        expected = ("member", "guest") if key in self.binding.clients else ("owner", "admin", "member")
        require(role in expected, "Missing team device or conflicting role. Hold the project.")

    def plan(self):
        review = self.binding
        require(review.action == "chat")
        project = self._state(39101, review.project)
        require(project["version"] == review.version, "Project changed. Review the new version.")
        members = self.roster()
        scoped = self._state(39100, review.channel_id).get("project_scoped")
        require(type(scoped) is bool)
        devices, invites = [], []
        for key in review.people:
            if key in members:
                self._current(key, members[key])
                role = "current"
            else:
                role = "guest" if key in review.clients else "member"
                invites.append(
                    {
                        "kind": 9000,
                        "tags": [["h", review.channel_id], ["p", key], ["role", role]],
                        "content": "",
                    }
                )
            device = {"key": key, "role": role}
            if key in review.clients:
                device["client_confirmation_sha256"] = review.client_confirmations[key]
            devices.append(device)
        commands = []
        if project.get("access") != review.access:
            body = {"id": review.project, "access": review.access, "confirm_project_scoping": True}
            if invites:
                body["audience_review"] = {"devices": devices, "expires_at": review.expires_at}
            commands.append(
                {
                    "kind": 44005,
                    "tags": [["h", review.channel_id], ["base", str(review.version)]],
                    "content": encoded(body).decode(),
                }
            )
        else:
            require(scoped, "Project role state conflicts with team scoping.")
        # An identical ACL with a missing device can resume only the approved 9000.
        # The relay independently checks the live grant, device, role and ACL.
        return {"approval": review.digest, "scope_team": not scoped, "commands": commands + invites}

    def _check_access(self, version):
        review = self.binding
        project = self._state(39101, review.project)
        require(
            project["version"] == version
            and project.get("access") == review.access
            and self._state(39100, review.channel_id).get("project_scoped") is True,
            "Access changed. Review the signed state before any further invitations.",
        )

    def apply(self, plan, digest):
        review = self.binding
        require(
            review.action == "chat"
            and os.environ.get("MLAI_PROJECT_MEMBERSHIP_APPLY") == "chat"
            and hashlib.sha256(encoded(plan)).hexdigest() == digest
            and plan == self.plan(),
            "Changing Chat requires exact approval and a matching fresh preview.",
        )
        version = review.version
        for command in plan["commands"]:
            review.check(review.organization, review.actor)
            if command["kind"] == 9000:
                self._check_access(version)
                require(command["tags"][1][1] not in self.roster())
            event = sign(self._key, **command)
            result = self._send(ORIGIN + "/events", event)
            require(
                isinstance(result, dict)
                and result.get("event_id") == event["id"]
                and result.get("accepted") is True,
                "Unconfirmed action. Inspect current project version and device membership.",
            )
            if event["kind"] == 44005:
                version += 1
        self._check_access(version)
        roster = self.roster()
        for key in review.people:
            self._current(key, roster.get(key))
        return {"confirmed": len(review.people), "version": version}
