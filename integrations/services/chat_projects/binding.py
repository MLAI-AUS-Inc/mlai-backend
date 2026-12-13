"""Local operator grants and reviewed import references. Neither names nor aliases confer access."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from uuid import UUID

from coincurve import PrivateKey


class ReviewRequired(Exception):
    """The trial must stop for review. Never include a private payload in this error."""


def require(condition, reason="Invalid Projects trial data."):
    if not condition:
        raise ReviewRequired(reason)


def uuid(value):
    try:
        require(isinstance(value, str) and str(UUID(value)) == value)
    except ValueError:
        raise ReviewRequired("Invalid Projects UUID.") from None
    return value


def hex_id(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))
    return value


def encoded(data):
    """Canonical local encoding, also used for Nostr hashes and exact NIP-98 request bytes."""
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate JSON field.")
    return result


def decoded(data):
    try:
        return json.loads(data, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ReviewRequired("Invalid Projects JSON.") from None


def private_file(path, maximum=65536):
    """Read a bounded, owner-only file; refuse symlinks, pipes and shared keys."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and info.st_size <= maximum,
                "Use a private regular file with mode 0600.")
        data = stream.read(maximum + 1)
        require(len(data) <= maximum)
        return data


@dataclass(frozen=True)
class Binding:
    """Exactly one community, private team, organization, actor and disposable device."""
    community_id: str
    channel_id: str
    organization: str
    actor: str
    device: str
    relay: str
    expires_at: int
    refs_sha256: str
    scopes: tuple[str, ...]

    @classmethod
    def load(cls, path: Path):
        data = decoded(private_file(path))
        require(isinstance(data, dict) and data.keys() == cls.__annotations__.keys())
        require(isinstance(data["scopes"], list))
        binding = cls(**{**data, "scopes": tuple(data["scopes"])})
        uuid(binding.community_id)
        uuid(binding.channel_id)
        hex_id(binding.device)
        hex_id(binding.relay)
        hex_id(binding.refs_sha256)
        require(binding.relay != binding.device)
        for name in (binding.actor, binding.organization):
            require(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_.:@-]{1,128}", name))
        require(type(binding.expires_at) is int and binding.expires_at <= time.time() + 86400)
        require(all(scope in ("read", "write", "pulse", "studio", "memory", "roo", "replay", "rooms")
                    for scope in binding.scopes))
        return binding

    def check(self, organization, actor, scope="read"):
        require(os.environ.get("MLAI_CHAT_PROJECTS_PILOT") == "1"
                and self.actor == actor and self.organization == organization
                and self.expires_at > time.time()
                and "read" in self.scopes and scope in self.scopes,
                "Projects trial not authorized for this request.")

    def signing_key(self, path):
        return signing_key(self.device, path)


def signing_key(device, path):
    """Load only the exact operator-authorized, owner-only device key."""
    try:
        secret = private_file(path, 70).decode("ascii").strip()
        key = PrivateKey(bytes.fromhex(hex_id(secret)))
    except ValueError:
        raise ReviewRequired("Invalid device signing key.") from None
    require(key.public_key_xonly.format().hex() == device, "Wrong signer device.")
    return key


class References:
    """An immutable many-to-many index. Ambiguous rewrites require operator review."""

    def __init__(self, binding: Binding, data: bytes):
        require(hashlib.sha256(data).hexdigest() == binding.refs_sha256,
                "Reference export has changed. Review and pin it again.")
        rows = decoded(data)
        require(isinstance(rows, list))
        forward, reverse = {}, {}
        for row in rows:
            require(isinstance(row, dict) and row.keys() == {
                "community_id", "channel_id", "entity", "entity_id", "source", "external_id",
            })
            require(row["community_id"] == binding.community_id and row["channel_id"] == binding.channel_id,
                    "Reference points outside this trial.")
            source, entity = row["source"], row["entity"]
            require(source in ("linear", "plane") and isinstance(entity, str)
                    and re.fullmatch("[a-z_]{1,48}", entity))
            external, native = uuid(row["external_id"]), uuid(row["entity_id"])
            key = (source, entity, external)
            require(native not in forward.setdefault(key, set()), "Duplicate import reference.")
            forward[key].add(native)
            reverse.setdefault((entity, native), set()).add((source, external))
        self._forward = MappingProxyType({key: tuple(sorted(ids)) for key, ids in forward.items()})
        self._reverse = MappingProxyType({key: tuple(sorted(ids)) for key, ids in reverse.items()})

    def resolve(self, source, entity, external):
        targets = self._forward.get((source, entity, uuid(external)), ())
        require(len(targets) == 1, "Missing or ambiguous source reference. Review required.")
        return targets[0]

    def originals(self, entity, native):
        refs = self._reverse.get((entity, uuid(native)), ())
        for source, external in refs:
            self.resolve(source, entity, external)
        return refs

    def check(self):
        require(all(len(targets) == 1 for targets in self._forward.values()),
                "Ambiguous source reference. Review required.")
        return len(self._forward)
