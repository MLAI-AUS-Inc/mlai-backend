"""Presentation of validated events from the owner's bound Dot room."""

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlsplit

from django.core import signing
from rest_framework.exceptions import ValidationError

from . import dot_interactions, dot_matrix as matrix
from .dot_assets import describe_asset
from .native_providers import PRIVATE_AGENTS

PROVIDER_HOME = "https://chatgpt.com/dots/home"
PRESENTATION = "au.mlai.dot.presentation"
CURSOR_SALT = "agent_runtime.dot_timeline.before.v1"
LEGACY_PAGE_SIZE = 75
PAGE_SIZE = 24
TASK_STATES = {"thinking", "inProgress", "needsInput", "completed", "failed", "interrupted", "unavailable"}


def provider_name(binding):
    product = PRIVATE_AGENTS.get(binding.app_id)
    return product.name if product else "ChatGPT"


def _provider_home(binding):
    product = PRIVATE_AGENTS.get(binding.app_id)
    return product.home if product else PROVIDER_HOME


def presentation(content):
    value = content.get(PRESENTATION)
    if isinstance(value, dict) and type(value.get("version")) is int and value["version"] == 1:
        return value
    return {}


def _original_picker_relation(event):
    """Match only the local reply metadata emitted by BridgeV2 for original messages."""
    content = event["content"]
    if "m.relates_to" not in content:
        return True
    relation = content["m.relates_to"]
    if not isinstance(relation, dict):
        return False
    reply = relation.get("m.in_reply_to")
    if not isinstance(reply, dict) or set(reply) != {"event_id"}:
        return False

    def valid_target(value):
        return isinstance(value, str) and value != event.get("event_id") and matrix.EVENT_ID.fullmatch(value) is not None

    formatted = content.get("formatted_body", "")
    if (not valid_target(reply["event_id"]) or not isinstance(formatted, str)
            or "<mx-reply" in formatted.lower()):
        return False
    if set(relation) == {"m.in_reply_to"}:
        return True
    # SetThread supplies a fallback target. A real SetReplyTo replaces it and
    # clears the omitempty flag. Neither target is used as the vote destination.
    thread_keys = {"rel_type", "event_id", "m.in_reply_to"}
    return (relation.get("rel_type") == "m.thread" and valid_target(relation.get("event_id"))
            and (set(relation) == thread_keys
                 or set(relation) == thread_keys | {"is_falling_back"} and relation["is_falling_back"] is True))


def _beeper_option_picker(binding, event):
    """Recognize the pinned Beeper converter's plain option_picker wire format."""
    content = event["content"]
    if (binding is None or binding.app_id != "openai-dot" or binding.act_as != binding.human or event.get("sender") != binding.dot
            or "state_key" in event or PRESENTATION in content or event.get("type") != matrix.POLL_START or content.get("msgtype") != "m.text"
            or "m.new_content" in content or not _original_picker_relation(event)):
        return False
    unsigned = event.get("unsigned", {})
    if not isinstance(unsigned, dict) or "redacted_because" in unsigned:
        return False
    relations = unsigned.get("m.relations", {})
    if not isinstance(relations, dict) or "m.replace" in relations:
        return False
    poll = matrix.poll_choices(event)
    if poll is None:
        return False
    raw = content[matrix.POLL_START]
    if (set(raw) != {"kind", "max_selections", "question", "answers"}
            or raw["kind"] != "org.matrix.msc3381.poll.disclosed" or set(raw["question"]) != {matrix.TEXT}):
        return False
    # Fixed-field elicitations end in a separate decline ID. Binary and tool
    # approvals use command IDs. Only an ordinary picker emits solely choice-N.
    for i, answer in enumerate(raw["answers"]):
        if set(answer) != {"id", matrix.TEXT} or answer["id"] != f"choice-{i}":
            return False
    labels = [answer["label"] for answer in poll["choices"]]
    if len(set(labels)) != len(labels):
        return False
    # Beeper's Markdown renderer pads the marker to the widest number in the list.
    width = len(str(len(labels))) + 1
    fallback = "\n".join(f"{str(i) + '.':<{width}} {label}" for i, label in enumerate(labels, 1))
    return content.get("body") == f"{poll['text']}\n\n{fallback}"


def interaction_kind(event, *, picker_binding=None):
    """Classify an original poll after its Dot sender and private room are verified."""
    if picker_binding is not None and _beeper_option_picker(picker_binding, event):
        return "question"
    kind = presentation(event["content"]).get("kind")
    if kind in ("question", "approval"):
        return kind
    return "unknown"


def read_cursor(binding, value):
    try:
        if not isinstance(value, str) or len(value) > 8192:
            raise ValueError
        revision, token = signing.loads(value, salt=CURSOR_SALT, max_age=24 * 60 * 60)
        if revision != binding.fingerprint() or not isinstance(token, str) or not 0 < len(token) <= 2048:
            raise ValueError
    except (ValueError, TypeError, signing.BadSignature):
        raise ValidationError("This conversation history cursor is no longer valid.") from None
    return token


def related_decisions(binding, event_id, *, check_edits=False):
    if check_edits:
        edits = binding.room_request("GET", f"relations/{quote(event_id, safe='')}/m.replace", params={"limit": 1})
        if edits.get("chunk") != [] or edits.get("next_batch"):
            raise matrix.BridgeUnavailable()
    related = binding.room_request("GET", f"relations/{quote(event_id, safe='')}/m.reference", params={"limit": 100})
    events = related.get("chunk")
    if not isinstance(events, list) or related.get("next_batch"):
        raise matrix.BridgeUnavailable()
    return [item for item in events if binding.accepts(item) and matrix.referenced_event(item) == event_id
            and matrix.poll_inactive(binding, item)]


def _poll(binding, event, recent, rich, decisions):
    parsed = matrix.poll_choices(event)
    kind = interaction_kind(event, picker_binding=binding if rich else None)
    item = {"kind": "poll", "interaction_kind": kind, "text": f"Review this request in {provider_name(binding)}."}
    if parsed is None:
        return {**item, "poll_state": "unavailable", "closed": True, "provider_url": _provider_home(binding)}
    item.update(parsed)
    state = "open" if kind == "question" else "unavailable"
    if kind != "question":
        item["provider_url"] = _provider_home(binding)
    # Matrix relation events and the poll start need not appear in the same history page.
    # Never enable a vote based only on the absence of a close event in a local window.
    if decisions is None:
        decisions, state = [], "unavailable"
        item["provider_url"] = _provider_home(binding)
    decisions = {d["event_id"]: d for d in (*recent, *decisions)
                 if matrix.referenced_event(d) == event["event_id"] and matrix.poll_inactive(binding, d)}
    votes = [d for d in decisions.values() if d["type"] == matrix.POLL_RESPONSE]
    ends = [d for d in decisions.values() if d["type"] == matrix.POLL_END]
    if votes:
        state = "submitted"
        if len(votes) == 1:
            vote = votes[0]["content"].get(matrix.POLL_RESPONSE)
            answers = vote.get("answers") if isinstance(vote, dict) else None
            if isinstance(answers, list) and len(answers) == 1 and answers[0] in [c["id"] for c in parsed["choices"]]:
                item["selected_choice"] = answers[0]
    if ends:
        state = "closed"
        latest = max(ends, key=lambda e: (e["origin_server_ts"], e["event_id"]))
        reason = latest["content"].get(matrix.TEXT)
        if isinstance(reason, str) and reason.strip():
            item["closure_text"] = reason[:2000]
    item.update(poll_state=state, closed=state != "open")
    if not rich and kind != "question":
        item["text"] += "\n" + "\n".join(c["label"] for c in item.pop("choices")) + "\n" + _provider_home(binding)
    return item


def _applied_content(binding, event, latest):
    """Apply only a same-sender, same-room authenticated Matrix replacement of this root."""
    relations = event.get("unsigned", {}).get("m.relations", {}) if isinstance(event.get("unsigned"), dict) else {}
    bundled = relations.get("m.replace") if isinstance(relations, dict) else None
    edits = [e for e in (latest.get((event["sender"], event["event_id"])), bundled)
             if binding.accepts(e) and e["sender"] == event["sender"] and e["type"] == event["type"]
             and e["content"].get("m.relates_to") == {"rel_type": "m.replace", "event_id": event["event_id"]}
             and isinstance(e["content"].get("m.new_content"), dict)]
    return max(edits, key=lambda e: (e["origin_server_ts"], e["event_id"]))["content"]["m.new_content"] if edits else event["content"]


def link_previews(content):
    """Beeper exposes URL previews; a preview is not evidence the Dot browsed or cited the page."""
    previews = content.get("com.beeper.linkpreviews")
    if not isinstance(previews, list):
        return []
    links = []
    seen = set()
    for preview in previews[:12]:
        if not isinstance(preview, dict):
            continue
        url, title = preview.get("matched_url"), preview.get("og:title")
        if (not isinstance(url, str) or not 0 < len(url) <= 2048 or not url.isprintable()
                or any(c.isspace() for c in url) or "\\" in url or not isinstance(title, str)
                or not title.strip() or preview.get("og:url", url) != url or url in seen):
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
                continue
            _ = parsed.port  # reject an invalid network port
        except ValueError:
            continue
        seen.add(url)
        links.append({"url": url, "title": title.strip()[:512]})
    return links


def room_message(binding, event, latest):
    """Project a verified original or edited message for both rendering and action checks."""
    content = _applied_content(binding, event, latest)
    relations = event["content"].get("m.relates_to")
    reply = relations.get("m.in_reply_to") if isinstance(relations, dict) else None
    item = {}
    previews = link_previews(content)
    if previews:
        item["link_previews"] = previews
    if (isinstance(reply, dict) and relations.get("is_falling_back", False) is False
            and relations.get("rel_type") in (None, "m.thread")
            and reply.get("room_id", binding.room) == binding.room and not reply.get("com.beeper.cross_room_id")):
        target = reply.get("event_id")
        if isinstance(target, str) and target != event["event_id"] and matrix.EVENT_ID.fullmatch(target):
            item["reply_to"] = target
    body, msgtype = content.get("body"), content.get("msgtype")
    text = body.strip()[:16000] if isinstance(body, str) else ""
    meta = presentation(content) if event["sender"] == binding.dot else {}
    if meta.get("kind") == "task" and msgtype == "m.notice":
        title, status = meta.get("title"), meta.get("status")
        if isinstance(title, str) and isinstance(status, str) and status in TASK_STATES:
            return {**item, "kind": "task", "text": text or title or f"{provider_name(binding)} task",
                    "task": {"title": title.strip()[:1024] or f"{provider_name(binding)} task", "status": status}}
    if meta.get("kind") == "handoff":
        return {**item, "kind": "unsupported", "text": text or f"Review in {provider_name(binding)}.", "provider_url": _provider_home(binding)}
    if msgtype in ("m.image", "m.file", "m.audio", "m.video"):
        # The media endpoint validates the referenced event and bytes again when opened.
        asset = describe_asset(binding, content)
        if asset:
            return {**item, "kind": "asset", "text": text or asset["name"], "asset": asset}
        return {**item, "kind": "unsupported", "text": text or "Attachment unavailable.", "provider_url": _provider_home(binding)}
    if msgtype in ("m.text", "m.notice") and text:
        return {**item, "kind": "notice" if msgtype == "m.notice" else "text", "text": text}
    return {**item, "kind": "unsupported", "text": text or f"This message can be viewed in {provider_name(binding)}.",
            "provider_url": _provider_home(binding)}


def _poll_states(binding, events, rich):
    pending = [event for event in events if event["type"] == matrix.POLL_START
               and event["sender"] == binding.dot and (rich or interaction_kind(event) == "question")
               and matrix.poll_choices(event) is not None]
    def read(event):
        event_id = event["event_id"]
        try:
            return event_id, related_decisions(binding, event_id, check_edits=rich and _beeper_option_picker(binding, event))
        except matrix.BridgeUnavailable:
            return event_id, None

    if len(pending) < 2:
        return dict(map(read, pending))
    # The room is already authenticated. Bound remote calls so multiple open polls
    # reconcile independently without scanning the entire history or serial timeouts.
    with ThreadPoolExecutor(max_workers=4) as readers:
        return dict(readers.map(read, pending))


def recent_messages(binding, before=None, rich=False):
    limit = PAGE_SIZE if rich else LEGACY_PAGE_SIZE
    params = {"dir": "b", "limit": limit}
    if before is not None:
        params["from"] = read_cursor(binding, before)
    page = binding.room_request("GET", "messages", params=params)
    chunk = page.get("chunk")
    if not isinstance(chunk, list) or len(chunk) > limit:
        raise matrix.BridgeUnavailable()
    events = []
    seen_ids = set()
    for event in chunk:
        if binding.accepts(event) and event["event_id"] not in seen_ids:
            seen_ids.add(event["event_id"])
            events.append(event)
    latest = {}
    for event in reversed(events):
        relation = event["content"].get("m.relates_to")
        if isinstance(relation, dict) and relation.get("rel_type") == "m.replace" and isinstance(relation.get("event_id"), str):
            latest[event["sender"], relation["event_id"]] = event
    poll_states = _poll_states(binding, events, rich)
    messages = []
    for event in reversed(events):
        if event["type"] in ("m.room.encrypted", "m.room.encryption"):
            raise matrix.BridgeUnavailable()
        relation = event["content"].get("m.relates_to")
        if isinstance(relation, dict) and relation.get("rel_type") == "m.replace":
            continue
        unsigned = event.get("unsigned")
        if isinstance(unsigned, dict) and unsigned.get("redacted_because"):
            continue
        if event["type"] == matrix.POLL_START and event["sender"] == binding.dot:
            item = _poll(binding, event, events, rich, poll_states.get(event["event_id"], []))
        elif event["type"] == "m.room.message":
            item = room_message(binding, event, latest)
        else:
            continue
        if not rich:
            item = {key: item[key] for key in ("text", "choices", "closed") if key in item}
        messages.append({"id": event["event_id"], "sender": "dot" if event["sender"] == binding.dot else "owner",
                         "at": event["origin_server_ts"], **item})
    result = {"messages": messages}
    if rich:
        if binding.app_id == "openai-dot":
            result["native_replies"] = True
        if dot_interactions.supports_reactions(binding):
            result["reaction_mode"] = "matrix"
            dot_interactions.hydrate(binding, result, events)
        token = page.get("end")
        within_link = all(not isinstance(e, dict) or type(e.get("origin_server_ts")) is not int
                          or e["origin_server_ts"] >= binding.since_ms for e in chunk)
        has_older = bool(chunk) and within_link and isinstance(token, str) and 0 < len(token) <= 2048 and token != params.get("from")
        result["next_cursor"] = signing.dumps([binding.fingerprint(), token], salt=CURSOR_SALT) if has_older else None
        result["binding_revision"] = binding.fingerprint()
    return result
