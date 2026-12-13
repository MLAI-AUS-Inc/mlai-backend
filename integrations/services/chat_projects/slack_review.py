"""Reviewed Slack grants and the signed Projects events they are allowed to use."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from datetime import date

from coincurve import PublicKeyXOnly

from .binding import (
    Binding,
    ReviewRequired,
    decoded,
    hex_id,
    private_file,
    require,
    uuid,
)
from .relay import Relay, tag, verify


def slack_id(value, prefix):
    require(
        isinstance(value, str) and re.fullmatch(f"[{prefix}][A-Z0-9]{{8,31}}", value), "Invalid Slack ID."
    )
    return value


@dataclass(frozen=True)
class Approval:
    project: str
    version: int
    workspace: str
    bot: str
    name: str
    lead: str
    clients: list[str]
    builders: list[str]
    members: dict[str, str]
    client_confirmations: dict[str, str]
    allow_reports: bool
    digest: str

    @classmethod
    def read(cls, binding: Binding, data: bytes, evidence_directory):
        doc = decoded(data)
        fields = {"community_id", "channel_id", "organization", "actor", "relay", "device", "expires_at"}
        require(
            isinstance(doc, dict)
            and doc.keys() == fields | (cls.__annotations__.keys() - {"digest"})
            and all(doc[key] == getattr(binding, key) for key in fields),
            "Approval must identify this exact Projects grant.",
        )
        item = cls(
            **{k: v for k, v in doc.items() if k not in fields}, digest=hashlib.sha256(data).hexdigest()
        )
        uuid(item.project)
        slack_id(item.workspace, "T")
        slack_id(item.bot, "UW")
        require(type(item.version) is int and item.version > 0 and type(item.allow_reports) is bool)
        require(
            isinstance(item.name, str) and re.fullmatch(r"project-[a-z0-9][a-z0-9_-]{0,71}", item.name),
            "Use a reviewed, non-sensitive project- channel name.",
        )
        require(
            isinstance(item.clients, list)
            and isinstance(item.builders, list)
            and isinstance(item.members, dict)
        )
        people = [hex_id(person) for person in [item.lead, *item.clients, *item.builders]]
        try:
            for person in people:
                PublicKeyXOnly(bytes.fromhex(person))
        except ValueError:
            raise ReviewRequired(
                "Invalid project member public key. Resolve placeholders before review."
            ) from None
        users = {slack_id(member, "UW") for member in item.members.values()}
        require(
            people
            and len(set(people)) == len(people) == len(users)
            and set(people) == item.members.keys()
            and item.bot not in users,
            "Map every project member to exactly one distinct human Slack account.",
        )
        require(
            item.clients
            and isinstance(item.client_confirmations, dict)
            and item.client_confirmations.keys() == set(item.clients),
            "Client confirmation gap. Hold this project for review.",
        )
        for digest in {hex_id(value) for value in item.client_confirmations.values()}:
            try:
                evidence = private_file(evidence_directory / f"client-{digest}.evidence", 8 * 1024 * 1024)
            except OSError:
                raise ReviewRequired(
                    "Missing private client confirmation. Hold this project for review."
                ) from None
            require(
                evidence.strip() and hashlib.sha256(evidence).hexdigest() == digest,
                "Client confirmation changed. Hold this project for review.",
            )
        return item


class ProjectReader(Relay):
    """Use only authenticated loopback reads for the approved team, project and exact request."""

    def _one(self, kind, by, *, relay_only):
        query = {"#h": [self.binding.channel_id], "kinds": [kind], "limit": 2, **by}
        if relay_only:
            query["authors"] = [self.binding.relay]
        events = self._post("/query", [query])
        require(isinstance(events, list) and len(events) == 1, "Missing or ambiguous Projects event.")
        event = events[0]
        verify(event, self.binding, (kind,), relay_only=relay_only)
        return event

    def check(self, approval: Approval):
        self.binding.check(self.binding.organization, self.binding.actor, "rooms")
        event = self._one(39101, {"#d": [approval.project]}, relay_only=True)
        row = decoded(event["content"])
        require(
            isinstance(row, dict)
            and tag(event, "d") == row.get("id") == approval.project
            and type(row.get("version")) is int
            and row["version"] == approval.version
            and tag(event, "v") == str(approval.version)
            and row.get("archived_at") is None
            and row.get("deleted_at") is None,
            "Project unavailable or changed since review.",
        )
        access = row.get("access")
        require(
            isinstance(access, dict)
            and access.get("lead") == approval.lead
            and all(
                isinstance(access.get(role), list)
                and sorted(hex_id(key) for key in access[role]) == sorted(getattr(approval, role))
                for role in ("clients", "builders")
            ),
            "Missing or changed project roles. Reconcile access first.",
        )

    def report(self, approval: Approval, event_id: str):
        require(approval.allow_reports, "This project has no Slack report permission.")
        event = self._one(44010, {"ids": [hex_id(event_id)]}, relay_only=False)
        require(
            event["id"] == event_id
            and event["pubkey"] in approval.clients
            and tag(event, "project") == approval.project
            and tag(event, "p") == approval.lead
            and 0 < event["created_at"] <= int(time.time()) + 60,
            "Report must be a verified current client's request to this lead.",
        )
        content = decoded(event["content"])
        require(
            isinstance(content, dict)
            and content.keys() <= {"type", "note", "start_date", "end_date"}
            and content.get("type") in ("hours", "breakdown")
            and ("start_date" in content) == ("end_date" in content)
        )
        text = [
            f"Request for {content['type']} in #{approval.name}",
            f"Requested by Slack user {approval.members[event['pubkey']]}",
        ]
        if "start_date" in content:
            start, end = content["start_date"], content["end_date"]
            require(
                all(
                    isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
                    for value in (start, end)
                )
            )
            try:
                require(date.fromisoformat(start) <= date.fromisoformat(end))
            except ValueError:
                raise ReviewRequired("Invalid report request dates.") from None
            text.append(f"From {start} through {end}")
        note = content.get("note", "")
        require(isinstance(note, str) and len(note.encode()) <= 2048 and "\x00" not in note)
        if note:
            text.append("Client note\n" + note)
        return "\n".join(text)
