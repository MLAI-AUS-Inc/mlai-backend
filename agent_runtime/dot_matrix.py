"""Private Dot DMs backed by a dedicated upstream ChatGPT Dots Matrix room."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import UUID

import requests
from django.conf import settings
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from urllib3.exceptions import HTTPError

POLL_START = "org.matrix.msc3381.poll.start"
POLL_END = "org.matrix.msc3381.poll.end"
POLL_RESPONSE = "org.matrix.msc3381.poll.response"
TEXT = "org.matrix.msc1767.text"
EVENT_ID = re.compile(r"^\$[^\s\x00-\x1f]{1,254}$")
TXN_ID = re.compile(r"^[a-zA-Z0-9_-]{16,80}$")
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class BridgeUnavailable(APIException):
    status_code = 503
    default_detail = "The ChatGPT Dot connection is temporarily unavailable."


class BindingChanged(APIException):
    status_code = 409
    default_detail = "This agent connection changed. Reopen the conversation."


def require_revision(binding, expected):
    if expected != binding.fingerprint():
        raise BindingChanged()


@dataclass(frozen=True)
class Binding:
    origin: str
    channel: str
    room: str
    human: str
    dot: str
    since_ms: int
    token: str = field(repr=False)
    service_users: tuple[str, ...] = ()
    retire_legacy_watch: bool = False
    # Set for bridge sign-in rooms: the appservice token acts as this owner account.
    act_as: str = field(default="", repr=False)
    provider_owner: str = ""
    app_id: str = "openai-dot"

    def request(self, method, path, *, version="v3", params=None, body=None, allow_missing=False):
        if self.act_as:
            params = {**(params or {}), "user_id": self.act_as}
        try:
            with requests.request(method, f"{self.origin}/_matrix/client/{version}/{path}",
                    headers={"Authorization": "Bearer " + self.token}, params=params,
                    json=body, timeout=(3, 6), allow_redirects=False, stream=True,
                    verify=settings.AGENT_RUNTIME_DOT_MATRIX_CA_FILE or True) as response:
                if response.status_code != 200 and not (allow_missing and response.status_code == 404):
                    raise BridgeUnavailable()
                status = response.status_code
                data = response.raw.read(MAX_RESPONSE_BYTES + 1, decode_content=True)
            if len(data) <= MAX_RESPONSE_BYTES:
                result = json.loads(data)
                if isinstance(result, dict):
                    if status == 200:
                        return result
                    if result.get("errcode") == "M_NOT_FOUND":
                        return None
        except (requests.RequestException, HTTPError, OSError, ValueError):
            raise BridgeUnavailable() from None
        raise BridgeUnavailable()

    def room_request(self, method, path, **kwargs):
        # Matrix versions endpoints individually. Relations are served under v1.
        version = "v1" if path.startswith("relations/") else "v3"
        return self.request(method, f"rooms/{quote(self.room, safe='')}/{path}", version=version, **kwargs)

    def verify_room(self):
        if self.request("GET", "account/whoami").get("user_id") != self.human:
            raise PermissionDenied("The Dot bridge account changed.")
        # Invitees may see history or join later. A joined-only inventory omits them.
        events = self.room_request("GET", "members").get("chunk")
        if not isinstance(events, list):
            raise BridgeUnavailable()
        memberships = {}
        for event in events:
            if not isinstance(event, dict) or not isinstance(event.get("content"), dict):
                raise BridgeUnavailable()
            member, state = event.get("state_key"), event["content"].get("membership")
            if (event.get("type") != "m.room.member" or event.get("room_id", self.room) != self.room
                    or not isinstance(member, str) or not member.startswith("@") or member in memberships
                    or state not in ("join", "invite", "leave", "ban", "knock")):
                raise BridgeUnavailable()
            memberships[member] = state
        people = {self.human, self.dot}
        audience = {member for member, state in memberships.items() if state in {"join", "invite"}}
        if (any(memberships.get(person) != "join" for person in people)
                or not audience.issubset(people.union(self.service_users))):
            raise PermissionDenied("The Dot bridge room is no longer one-to-one.")
        rules = self.room_request("GET", "state/m.room.join_rules")
        history = self.room_request("GET", "state/m.room.history_visibility")
        if rules.get("join_rule") != "invite" or history.get("history_visibility") not in {"invited", "joined", "shared"}:
            raise PermissionDenied("The Dot bridge room is no longer private.")
        if self.room_request("GET", "state/m.room.encryption", allow_missing=True) is not None:
            raise BridgeUnavailable("This Dot bridge needs an encryption-capable Matrix client.")

    def accepts(self, event):
        return (isinstance(event, dict) and (event.get("sender") in (self.dot, self.human)
                or self.provider_owner and event.get("sender") == self.provider_owner)
                and event.get("room_id", self.room) == self.room
                and type(event.get("origin_server_ts")) is int
                and event["origin_server_ts"] >= self.since_ms
                and EVENT_ID.fullmatch(str(event.get("event_id", ""))) is not None
                and isinstance(event.get("type"), str) and isinstance(event.get("content"), dict))

    def fingerprint(self):
        identity = json.dumps([self.origin, self.room, self.channel, self.human, self.dot,
                               self.since_ms, self.service_users] + ([self.provider_owner] if self.provider_owner else []))
        if self.app_id != "openai-dot":
            identity = json.dumps([self.app_id, identity])
        return hashlib.sha256(identity.encode()).hexdigest()

    def send(self, kind, transaction_id, content):
        receipt = self.room_request("PUT", f"send/{kind}/{transaction_id}", body=content)
        event_id = receipt.get("event_id", "")
        if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
            raise BridgeUnavailable()
        return {"event_id": event_id}


def provisioned_binding(installation):
    """Read operator-owned room configuration, which may still need owner linking."""
    filename = settings.AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE
    if not filename or installation.app_id != "openai-dot":
        return None, None
    origin = settings.AGENT_RUNTIME_DOT_MATRIX_ORIGIN.rstrip("/")
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
        raise BridgeUnavailable()
    try:
        with Path(filename).open("rb") as config:
            values = json.loads(config.read(256 * 1024 + 1))
        entry = values.get(str(installation.pk)) if isinstance(values, dict) else None
        if entry is None:
            return None, None
        if str(entry["owner_id"]) != str(installation.owner_id):
            raise ValueError("Owner mismatch")
        channel, room, human, dot, token = (entry[key] for key in ("channel", "room", "human", "dot", "token"))
        since_ms = entry["since_ms"]
        services = entry.get("service_users", [])
        retire = entry.get("retire_legacy_watch", False)
        if (not all(isinstance(value, str) and value and len(value) <= 1024 and value.isprintable()
                    and not any(character.isspace() for character in value)
                    for value in (channel, room, human, dot, token))
                or not room.startswith("!") or not human.startswith("@") or not dot.startswith("@")
                or human == dot or type(since_ms) is not int or since_ms <= 0 or type(retire) is not bool):
            raise ValueError("Invalid Dot room binding")
        if str(UUID(channel)) != channel:
            raise ValueError("Invalid DM identifier")
        if (not isinstance(services, list) or len(services) > 2 or
                any(not isinstance(service, str) or not service.startswith("@") or
                    len(service) > 255 or not service.isprintable() or
                    any(character.isspace() for character in service) or service in {human, dot}
                    for service in services) or len(services) != len(set(services))):
            raise ValueError("Invalid bridge service identities")
        nonce = entry.get("link_state_sha256")
        if "link_state_sha256" in entry:
            if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{64}", nonce):
                raise ValueError("Invalid link proof")
            if any(str(other) != str(installation.pk) and isinstance(row, dict)
                    and (row.get("room") == room or row.get("channel") == channel)
                    for other, row in values.items()):
                raise ValueError("This room is already assigned to another installation")
        return Binding(origin, channel, room, human, dot, since_ms, token, tuple(sorted(services)), retire), nonce
    except (KeyError, TypeError, ValueError, OSError):
        raise BridgeUnavailable() from None


def configured_binding(installation):
    """The owner's one-click bridge room first, else an operator file binding.

    Broker-created file bindings become usable only after this exact handoff completed.
    """
    from . import bridge_signin, dot_link
    binding = bridge_signin.binding_for(installation)
    if binding is not None:
        return binding
    binding, nonce = provisioned_binding(installation)
    if binding is None or bridge_signin.has_link_history(installation):
        return None
    if nonce is None:
        return None if dot_link.pilot(installation) else binding
    return dot_link.confirmed_binding(installation, binding, nonce)


def available_room(installation, channel):
    from . import native_providers
    if (not installation.is_active or installation.state != "active" or
            installation.app_id in native_providers.PRIVATE_AGENTS and
            not native_providers.private_dm_available(installation.app_id, installation.owner_id)):
        raise PermissionDenied("This agent connection is inactive.")
    binding = configured_binding(installation)
    if binding is None or binding.channel != str(channel) or binding.app_id != installation.app_id:
        raise NotFound("No agent connection exists for this DM.")
    from . import dot_link
    if binding.act_as:
        dot_link.require_membership(installation)
    else:
        dot_link.current(installation)
    binding.verify_room()
    return binding


def poll_choices(event):
    content = event["content"].get(POLL_START)
    if (not isinstance(content, dict) or type(content.get("max_selections")) is not int
            or content["max_selections"] != 1):
        return None
    question = content.get("question")
    answers = content.get("answers")
    if not isinstance(question, dict) or not isinstance(answers, list) or not 1 <= len(answers) <= 20:
        return None
    label = question.get(TEXT)
    if not isinstance(label, str) or not label or len(label) > 4000:
        return None
    choices = []
    for answer in answers:
        if not isinstance(answer, dict):
            return None
        key, text = answer.get("id"), answer.get(TEXT)
        if (not isinstance(key, str) or not 1 <= len(key) <= 128 or not isinstance(text, str)
                or not 1 <= len(text) <= 1024 or any(choice["id"] == key for choice in choices)):
            return None
        choices.append({"id": key, "label": text})
    return {"text": label, "choices": choices}


def referenced_event(event):
    relation = event["content"].get("m.relates_to")
    return relation.get("event_id") if isinstance(relation, dict) and relation.get("rel_type") == "m.reference" else None


def poll_inactive(binding, event):
    return ((event.get("type") == POLL_END and event["sender"] == binding.dot)
            or (event.get("type") == POLL_RESPONSE and event["sender"] == binding.human))


def recent_messages(binding, before=None, rich=False):
    from . import dot_timeline
    return dot_timeline.recent_messages(binding, before, rich)


def send_text(binding, text, transaction_id, *, reply_to=None):
    if (not isinstance(text, str) or not text.strip() or not 1 <= len(text.encode()) <= 12000
            or "\x00" in text or not isinstance(transaction_id, str) or not TXN_ID.fullmatch(transaction_id)):
        raise ValidationError("Enter a message of up to 12,000 bytes.")
    # Approval commands are consumed by BridgeV2. Keep text separate from votes.
    if text.lstrip().casefold().startswith("!"):
        raise ValidationError("Use the choices on the approval card.")
    content = {"msgtype": "m.text", "body": text}
    if reply_to is not None:
        from .dot_interactions import require_target
        require_target(binding, reply_to)
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    return binding.send("m.room.message", "mlai-text-" + transaction_id, content)


def vote(binding, event_id, choice, *, binding_revision=None):
    if binding_revision is not None:
        require_revision(binding, binding_revision)
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id) or not isinstance(choice, str):
        raise ValidationError("Invalid Dot choice.")
    event_path = quote(event_id, safe="")
    event = binding.room_request("GET", f"event/{event_path}")
    if (not binding.accepts(event) or event["event_id"] != event_id
            or event.get("type") != POLL_START or event["sender"] != binding.dot):
        raise PermissionDenied("This question is not from your Dot.")
    from . import dot_timeline
    if (dot_timeline.interaction_kind(event, picker_binding=binding if binding_revision is not None else None) != "question" or
            isinstance(event.get("unsigned"), dict) and event["unsigned"].get("redacted_because")):
        raise ValidationError(f"Review this request in {dot_timeline.provider_name(binding)}.")
    poll = poll_choices(event)
    if poll is None or choice not in {answer["id"] for answer in poll["choices"]}:
        raise ValidationError("This choice is unavailable.")
    decisions = dot_timeline.related_decisions(binding, event_id, check_edits=dot_timeline.PRESENTATION not in event["content"])
    owner_votes = [item for item in decisions if item["type"] == POLL_RESPONSE]
    # A client may have lost the first receipt, even if the Dot has since closed the poll.
    if len(owner_votes) == 1 and owner_votes[0]["content"].get(POLL_RESPONSE) == {"answers": [choice]}:
        return {"event_id": owner_votes[0]["event_id"]}
    if decisions:
        raise ValidationError("This question has already been answered or closed.")
    transaction_id = hashlib.sha256(event_id.encode()).hexdigest()
    receipt = binding.send(POLL_RESPONSE, "mlai-vote-" + transaction_id,
                           {POLL_RESPONSE: {"answers": [choice]},
                            "m.relates_to": {"rel_type": "m.reference", "event_id": event_id}})
    # Matrix reuses the first result for this transaction, including concurrent
    # submissions from a second device that selected a different choice.
    receipt_event = binding.room_request("GET", f"event/{quote(receipt['event_id'], safe='')}")
    if (not binding.accepts(receipt_event) or receipt_event["sender"] != binding.human
            or referenced_event(receipt_event) != event_id or receipt_event["type"] != POLL_RESPONSE
            or receipt_event["content"].get(POLL_RESPONSE) != {"answers": [choice]}):
        raise ValidationError("The bridge did not record that choice.")
    return receipt


def _shared_reply_body(binding, parent_id, event):
    if (not binding.accepts(event) or event["type"] != "m.room.message"
            or event["sender"] != binding.dot or event["event_id"] == parent_id):
        return None
    content = event["content"]
    relation = content.get("m.relates_to")
    if (content.get("msgtype") != "m.text" or not isinstance(relation, dict)
            or relation.get("is_falling_back", False) is not False
            or "m.new_content" in content
            or any(key.startswith(("m.poll.", "org.matrix.msc3381.poll.")) for key in content)):
        return None
    reply = relation.get("m.in_reply_to")
    if not isinstance(reply, dict) or reply.get("event_id") != parent_id:
        return None
    if any(reply[key] != binding.room for key in ("room_id", "com.beeper.cross_room_id") if key in reply):
        return None
    if "rel_type" in relation or "event_id" in relation:
        if relation.get("rel_type") != "m.thread" or relation.get("event_id") != parent_id:
            return None

    body = content.get("body")
    if not isinstance(body, str):
        return None
    # A legacy Matrix rich reply prepends quoted lines and one blank separator.
    # Suppress malformed or quote-only fallbacks so private text cannot escape.
    body = body.replace("\r\n", "\n")
    if body.startswith(">"):
        quoted, separator, body = body.partition("\n\n")
        if not separator or any(not line.startswith(">") for line in quoted.split("\n")):
            return None
    if not body.strip() or body.lstrip().lower().startswith("<mx-reply") or "\x00" in body:
        return None
    try:
        if len(body.encode()) > 12000:
            return None
    except UnicodeEncodeError:
        return None
    return body


def reply_to_shared_request(binding, event_id):
    """Require an explicit native reply to the exact outbound shared-room message."""
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
        raise BridgeUnavailable()
    # Synapse indexes m.thread relations. Standalone m.in_reply_to has no rel_type
    # and needs a bounded scan of the private room's recent Dot text events.
    parent = quote(event_id, safe="")
    room_filter = json.dumps({"types": ["m.room.message"], "senders": [binding.dot]})
    for path, params in (
            (f"relations/{parent}/m.thread", {"limit": 50}),
            ("messages", {"dir": "b", "limit": 50, "filter": room_filter})):
        page = binding.room_request("GET", path, params=params)
        events = page.get("chunk")
        if not isinstance(events, list) or len(events) > 50 or page.get("next_batch"):
            raise BridgeUnavailable()
        for event in reversed(events):
            text = _shared_reply_body(binding, event_id, event)
            if text is not None:
                return text
    return None
