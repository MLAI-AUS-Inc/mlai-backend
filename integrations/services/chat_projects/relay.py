"""Signed NIP-98 requests to the disposable loopback relay only."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time

import requests
from coincurve import PublicKeyXOnly

from .binding import Binding, ReviewRequired, decoded, encoded, hex_id, require

ORIGIN = "http://127.0.0.1:55930"
PAGE = 500
MAX_RESPONSE = 80 * 1024 * 1024


def digest(event):
    fields = ("pubkey", "created_at", "kind", "tags", "content")
    return hashlib.sha256(encoded([0, *(event[field] for field in fields)])).digest()


def sign(key, kind, tags, content="", *, created_at=None):
    event = {
        "kind": kind, "tags": tags, "content": content,
        "created_at": int(time.time()) if created_at is None else created_at,
        "pubkey": key.public_key_xonly.format().hex(),
    }
    raw_id = digest(event)
    return {**event, "id": raw_id.hex(), "sig": key.sign_schnorr(raw_id).hex()}


def tag(event, field, *, optional=False):
    values = [row for row in event["tags"] if row[0] == field]
    if not values and optional:
        return None
    require(len(values) == 1 and len(values[0]) >= 2)
    return values[0][1]


def verify(event, binding: Binding, kinds, *, relay_only=True):
    try:
        require(isinstance(event, dict) and event["kind"] in kinds
                and type(event["created_at"]) is int and isinstance(event["content"], str)
                and isinstance(event["tags"], list) and all(
                    isinstance(row, list) and row and all(isinstance(v, str) for v in row)
                    for row in event["tags"]
                ))
        # Group discovery events carry the address in d, not h.
        field = "d" if event["kind"] in (39000, 39002) else "h"
        require(tag(event, field) == binding.channel_id)
        signer = hex_id(event["pubkey"])
        require(not relay_only or signer == binding.relay)
        expected = digest(event)
        require(hex_id(event["id"]) == expected.hex()
                and PublicKeyXOnly(bytes.fromhex(signer)).verify(bytes.fromhex(event["sig"]), expected))
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ReviewRequired("Invalid signed Projects event.") from None


class Relay:
    """One disposable signer. No redirects, cookies, env proxies, retries or arbitrary origins."""

    def __init__(self, binding: Binding, key):
        self.binding = binding
        self._key = key
        require(key.public_key_xonly.format().hex() == binding.device)

    def _post(self, path, data):
        binding = self.binding
        binding.check(binding.organization, binding.actor, "write" if path == "/events" else "read")
        return self._send(ORIGIN + path, data)

    def _send(self, url, data):
        """Shared transport, called only with a pinned URL after authorization."""
        body = encoded(data)
        auth = sign(self._key, 27235, [
            ["u", url], ["method", "POST"], ["payload", hashlib.sha256(body).hexdigest()],
            ["nonce", secrets.token_hex(16)],
        ])
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Nostr " + base64.b64encode(encoded(auth)).decode(),
        }
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.post(url, data=body, headers=headers, stream=True, timeout=(3, 30),
                                  allow_redirects=False) as response:
                    require(response.status_code == 200, "Projects request denied or unavailable.")
                    result = bytearray()
                    for chunk in response.iter_content(65536):
                        require(len(result) + len(chunk) <= MAX_RESPONSE)
                        result.extend(chunk)
                    return decoded(result)
        except requests.RequestException:
            raise ReviewRequired("Projects relay unavailable. Check receipts before any retry.") from None

    def events(self, kinds):
        """Read one signed team, including same-second page boundaries."""
        require(kinds and set(kinds) <= {39100, 39101, 39102, 39103, 44007, 44009})
        relay_only = 44007 not in kinds
        require(relay_only or list(kinds) == [44007])
        query = {"kinds": list(kinds), "#h": [self.binding.channel_id], "limit": PAGE}
        if relay_only:
            query["authors"] = [self.binding.relay]
        previous = None
        for _ in range(2000):
            page = self._post("/query", [query.copy()])
            require(isinstance(page, list) and len(page) <= PAGE)
            for event in page:
                verify(event, self.binding, kinds, relay_only=relay_only)
                cursor = (-event["created_at"], event["id"])
                require(previous is None or previous < cursor, "Incomplete Projects page.")
                previous = cursor
                yield event
            if len(page) < PAGE:
                return
            query.update(until=-previous[0], before_id=previous[1])
        raise ReviewRequired("Trial too large for a complete read.")

    def command(self, kind, tags, body, created_at):
        require(kind in (44002, 44003))
        return sign(self._key, kind, [["h", self.binding.channel_id], *tags],
                    encoded(body).decode(), created_at=created_at)

    def publish(self, command):
        """Require the relay's acknowledgement for this exact signed command ID."""
        verify(command, self.binding, (44002, 44003), relay_only=False)
        require(command["pubkey"] == self.binding.device)
        result = self._post("/events", command)
        require(isinstance(result, dict) and result.get("event_id") == command["id"]
                and result.get("accepted") is True,
                "Command unconfirmed. Reconcile the receipt before retrying.")
