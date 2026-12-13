"""Read one owner-reviewed Chat project. Sharing in Slack needs a separate review."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

from coincurve import PublicKeyXOnly

from .binding import decoded, encoded, hex_id, private_file, require, uuid
from .slack_review import Approval


@dataclass(frozen=True)
class Review:
    """One exact version of an existing project and its complete desired access."""

    community_id: str
    channel_id: str
    device: str
    relay: str
    actor: str
    organization: str
    expires_at: int
    project: str
    version: int
    lead: str
    clients: list[str]
    builders: list[str]
    client_confirmations: dict[str, str]
    action: str
    digest: str

    @property
    def access(self):
        return {"lead": self.lead, "clients": self.clients, "builders": self.builders}

    @property
    def people(self):
        return [self.lead, *self.clients, *self.builders]

    def check(self, organization, actor, scope="rooms"):
        require(
            self.organization == organization
            and self.actor == actor
            and scope == "rooms"
            and self.expires_at > time.time(),
            "Expired review or different operator.",
        )

    @classmethod
    def load(cls, path, organization, actor):
        raw = private_file(path, 1024 * 1024)
        doc = decoded(raw)
        require(isinstance(doc, dict))
        extra = doc.pop("slack", None)
        require(doc.keys() == cls.__annotations__.keys() - {"digest"})
        review = cls(**doc, digest=hashlib.sha256(raw).hexdigest())
        require(
            review.action in ("chat", "slack")
            and bool(actor)
            and bool(organization)
            and type(review.expires_at) is int
            and review.expires_at <= time.time() + 86400
            and type(review.version) is int
            and review.version > 0
            and isinstance(review.clients, list)
            and review.clients
            and isinstance(review.builders, list)
            and isinstance(review.client_confirmations, dict)
            and review.device != review.relay
            and len(set(review.people)) == len(review.people) <= 500
            and set(review.clients) == review.client_confirmations.keys(),
            "Confirm every project role, client and expiry before review.",
        )
        review.check(organization, actor)
        for value in (review.community_id, review.channel_id, review.project):
            uuid(value)
        for person in (review.device, review.relay, *review.people):
            PublicKeyXOnly(bytes.fromhex(hex_id(person)))
        for key, digest in review.client_confirmations.items():
            evidence = private_file(path.parent / f"client-{hex_id(digest)}.evidence", 8 * 1024 * 1024)
            receipt = decoded(evidence)
            require(
                isinstance(receipt, dict)
                and hashlib.sha256(evidence).hexdigest() == digest
                and all(
                    receipt.get(field) == doc[field] for field in ("community_id", "channel_id", "project")
                )
                and receipt.get("device") == key
                and receipt.get("allow_project_history") is True
                and isinstance(receipt.get("owner_confirmation"), str)
                and receipt["owner_confirmation"].strip().casefold()
                not in ("", "unknown", "tbc", "tbd", "pending")
                and not receipt["owner_confirmation"].strip().startswith("<")
                and (review.action != "slack" or receipt.get("allow_private_slack") is True),
                "Require an owner-confirmed client, specific project and approved history.",
            )
        if review.action == "chat":
            require(extra is None)
            return review, None, None
        require(
            isinstance(extra, dict)
            and extra.keys()
            == {
                "name",
                "members",
                "workspace",
                "bot",
                "channel",
                "remove",
                "previous_approval",
                "existing_channels_reviewed",
            }
            and extra["existing_channels_reviewed"] is True,
            "Review existing channels before provisioning.",
        )
        fields = {k: v for k, v in doc.items() if k != "action"}
        fields.update({k: extra[k] for k in ("name", "members", "workspace", "bot")})
        approval = Approval.read(review, encoded({**fields, "allow_reports": False}), path.parent)
        return review, approval, extra
