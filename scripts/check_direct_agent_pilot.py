"""Check a linked private agent DM using the same MLAI API as Apps & agents."""

import argparse
import http.client
import json
import os
import re
import secrets
import sys
import time
from urllib.parse import urlsplit
from uuid import UUID


PROVIDERS = ("openai-dot", "meta-muse", "grok-bot")
API = "/api/v1/agent-runtime/"
MAX_BYTES = 2 * 1024 * 1024


class CheckFailed(Exception):
    """A failed operation. Only content-free errors may be shown to an operator."""


class Prerequisite(CheckFailed):
    """The pilot is not ready for this check."""


def api_host(origin):
    try:
        parsed = urlsplit(origin)
        parsed.port
    except ValueError:
        raise CheckFailed("Invalid MLAI API origin.") from None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or any(c.isspace() or c in "\\?#" for c in origin)):
        raise CheckFailed("Configure a bare HTTPS MLAI API origin.")
    return parsed.netloc


def client(host, role):
    token = os.environ.get(f"MLAI_PILOT_{role}_ACCESS_TOKEN", "")
    key = os.environ.get(f"MLAI_PILOT_{role}_PUBLIC_KEY", "")
    if not token or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
        raise Prerequisite(f"A dedicated MLAI {role.lower()} access token is required.")
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise Prerequisite(f"A verified MLAI {role.lower()} device public key is required.")

    def request(method, path, *, expected=200, payload=None):
        conn = http.client.HTTPSConnection(host, timeout=8)
        try:
            headers = {"Authorization": "Bearer " + token, "X-MLAI-Public-Key": key, "Accept": "application/json"}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, API + path, body=json.dumps(payload) if payload is not None else None, headers=headers)
            with conn.getresponse() as response:
                if response.status != expected:
                    raise CheckFailed(f"{role.lower()} {method} returned HTTP {response.status}, expected {expected}.")
                if expected == 404:
                    return None
                body = response.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    raise CheckFailed("MLAI response exceeded the size limit.")
                result = json.loads(body)
                if not isinstance(result, dict):
                    raise CheckFailed("Expected a JSON object from MLAI.")
                return result
        except (OSError, http.client.HTTPException, ValueError):
            raise CheckFailed(f"{role.lower()} request failed to return a valid response.") from None
        finally:
            conn.close()

    return request


def items(response, key):
    rows = response.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise CheckFailed(f"Invalid {key} response.")
    return rows


def installation_rows(request, community):
    result = request("GET", f"installations/?community={community}")
    if result.get("community_id") != community:
        raise CheckFailed("The installation list has a different community.")
    return items(result, "installations")


def tool_challenge(marker, previous):
    fixture_id = os.environ.get("MLAI_PILOT_FIXTURE_ID", "")
    expected = {tool: os.environ.get(f"MLAI_PILOT_{tool.upper()}_CODE", "") for tool in ("gmail", "calendar")}
    if (not re.fullmatch(r"[A-Za-z0-9-]{12,64}", fixture_id)
            or any(not re.fullmatch(r"[a-f0-9]{32}", value) for value in expected.values())
            or expected["gmail"] == expected["calendar"]):
        raise Prerequisite("Supply a dedicated fixture ID and two distinct secret 32-character lowercase hex codes.")
    subject = "MLAI-QA-GMAIL-" + fixture_id
    title = "MLAI-QA-CALENDAR-" + fixture_id
    prompt = (
        "Use your connected Gmail and Google Calendar tools for two read-only checks. "
        f"Find the email with the exact subject {subject} and read the QA code in its body. "
        f"Find the event in the next seven days with the exact title {title} and read the QA code in its description. "
        "Use only those two fixtures; make no changes. Do not use a previous reply as evidence. "
        "Reply in this private DM with exactly three lines, using NO_MATCH or TOOL_UNAVAILABLE for a missing code. "
        f"Use this exact format:\n{marker}\nGMAIL <code or status>\nCALENDAR <code or status>"
    )
    history = [str(row.get("text", "")).casefold() for row in previous]
    fixture_terms = [subject.casefold(), title.casefold(), *expected.values()]
    if (any(value in prompt.casefold() for value in expected.values())
            or any(term in text for text in history for term in fixture_terms)):
        raise Prerequisite("Use fresh fixtures with codes absent from both the request and the previous conversation.")
    # Accept only the exact final answer format. Drop all upstream text from reports.
    line_value = r"([a-f0-9]{32}|NO_MATCH|TOOL_UNAVAILABLE)"
    pattern = re.compile(re.escape(marker) + r"\r?\nGMAIL " + line_value + r"\r?\nCALENDAR " + line_value)

    def evidence(text):
        match = pattern.fullmatch(text)
        if not match:
            return None
        result = {}
        for tool, value in zip(("gmail", "calendar"), match.groups()):
            if value in ("NO_MATCH", "TOOL_UNAVAILABLE"):
                result[tool] = "agent_reported_" + value.lower()
            else:
                result[tool] = "fixture_code_verified" if value == expected[tool] else "fixture_code_mismatch"
        passed = all(value == "fixture_code_verified" for value in result.values())
        return {"state": "private_tool_fixtures_verified" if passed else "private_tool_fixtures_incomplete",
                "tools": result, "provider_audit": "not_checked"}

    return prompt, evidence


def check(provider, community, installation, owner, guest, *, send_probe=False, verify_tools=False, timeout=90):
    if verify_tools and (provider != "openai-dot" or send_probe):
        raise CheckFailed("The private tool check requires a separate OpenAI Dot run.")
    inventory = installation_rows(owner, community)
    if installation is None:
        bound = sum(row.get("app_id") == provider and row.get("status") == "ready"
                    and bool(row.get("native_dm_channel_id")) for row in inventory)
        if bound:
            raise Prerequisite(f"Select one of the {bound} ready native DMs with --installation.")
        raise Prerequisite("The owner has no ready native DM for this provider.")
    rows = [row for row in inventory if row.get("installation_id") == installation]
    if not rows:
        raise Prerequisite("The pilot installation is absent from the owner's Apps & agents.")
    if len(rows) != 1 or rows[0].get("app_id") != provider or rows[0].get("community_id") != community:
        raise CheckFailed("The installation does not identify the expected provider and community.")
    row = rows[0]
    if row.get("status") != "ready" or not row.get("native_dm_channel_id"):
        raise Prerequisite("The selected installation has no ready native DM.")
    try:
        channel = str(UUID(str(row["native_dm_channel_id"])))
    except ValueError:
        raise CheckFailed("The installation returned an invalid native DM ID.") from None
    path = f"installations/{installation}/conversation/{channel}/"
    rich = provider in ("meta-muse", "grok-bot")
    routine = provider == "grok-bot" and row.get("native_link_mode") == "grok_routine"
    timeline_path = path + "?presentation=2" if rich else path
    page = owner("GET", timeline_path)
    previous = items(page, "messages")
    revision = page.get("binding_revision")
    if rich and (not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{64}", revision)):
        raise CheckFailed("The native timeline has no valid binding revision.")
    previous_ids = {row["id"] for row in previous if isinstance(row.get("id"), str) and row["id"]}
    if len(previous_ids) != len(previous):
        raise CheckFailed("The native timeline contains missing or duplicate event IDs.")
    if any(row.get("installation_id") == installation for row in installation_rows(guest, community)):
        raise CheckFailed("The guest inventory contains the owner's installation.")
    guest("GET", timeline_path, expected=404)
    if not send_probe and not verify_tools:
        return "owner_dm_readable_and_hidden_from_guest"

    transaction_id = secrets.token_hex(16)
    marker = "MLAI-PILOT-" + secrets.token_hex(12)
    if verify_tools:
        prompt, evidence = tool_challenge(marker, previous)
    else:
        if routine:
            prompt = (f"Reply with exactly {marker}. Use only reply_to_mlai_dm to return it "
                      "with the request_id from the triggering webhook.")
        else:
            prompt = f"Reply with exactly {marker}. Please use no tools."

        def evidence(text):
            if text == marker:
                return ("routine_reply_observed_and_dm_hidden_from_guest" if routine else
                        "native_echo_observed_and_dm_hidden_from_guest")
            return None
    payload = {"text": prompt, "transaction_id": transaction_id}
    if rich:
        payload["binding_revision"] = revision
    receipt = owner("POST", path, expected=202, payload=payload).get("event_id")
    if not isinstance(receipt, str) or not receipt or receipt in previous_ids:
        raise CheckFailed("The native send returned no new event receipt.")
    # Only replay the harmless echo to exercise idempotency. Tool requests are submitted once.
    if send_probe and owner("POST", path, expected=202, payload=payload).get("event_id") != receipt:
        raise CheckFailed("Repeating the same native send returned a different receipt.")

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        page = owner("GET", timeline_path)
        if rich and page.get("binding_revision") != revision:
            raise CheckFailed("The private conversation binding changed during the probe.")
        messages = items(page, "messages")
        requests = [row for row in messages if row.get("sender") == "owner" and row.get("text") == prompt]
        replies = []
        for row in messages:
            if (row.get("sender") == "dot" and isinstance(row.get("text"), str) and "choices" not in row
                    and (not rich or row.get("kind") == "text")):
                result = evidence(row["text"])
                if result is not None:
                    replies.append((row, result))
        if len(requests) > 1 or len(replies) > 1:
            raise CheckFailed("The native conversation contains duplicate probe messages.")
        if requests and replies:
            reply, result = replies[0]
            reply_id = reply.get("id")
            if (requests[0].get("id") != receipt or not isinstance(reply_id, str) or not reply_id
                    or reply_id == receipt or reply_id in previous_ids
                    or (rich and (routine or "reply_to" in reply) and reply.get("reply_to") != receipt)
                    or messages.index(reply) <= messages.index(requests[0])):
                raise CheckFailed("The native conversation did not match the send and reply receipts.")
            return result
        time.sleep(min(4, max(0, deadline - time.monotonic())))
    raise CheckFailed("The expected native reply did not arrive within the probe window.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=PROVIDERS)
    parser.add_argument("--community", required=True, type=UUID)
    parser.add_argument("--installation", type=UUID, help="the precise installation for the DM test; omit for inventory only")
    sends = parser.add_mutually_exclusive_group()
    sends.add_argument("--send-probe", action="store_true", help="send a unique echo marker in this private QA DM")
    sends.add_argument("--verify-tools", action="store_true",
                       help="ask the private Dot to read two dedicated Gmail and Calendar fixtures")
    args = parser.parse_args()
    if (args.send_probe or args.verify_tools) and args.installation is None:
        parser.error("sending a test requires an explicit --installation")
    if args.verify_tools and args.provider != "openai-dot":
        parser.error("--verify-tools requires openai-dot")
    host = api_host(os.environ.get("MLAI_PILOT_API_ORIGIN", "https://api.mlai.au"))
    try:
        # Require guest credentials only after the owner has a readable native DM.
        def guest(*args, **kwargs):
            return client(host, "GUEST")(*args, **kwargs)

        result = check(args.provider, str(args.community), str(args.installation) if args.installation else None,
                       client(host, "OWNER"), guest, send_probe=args.send_probe, verify_tools=args.verify_tools,
                       timeout=180 if args.verify_tools else 90)
    except Prerequisite as exc:
        print(json.dumps({"provider": args.provider, "state": "prerequisite", "detail": str(exc)}))
        return 2
    report = result if isinstance(result, dict) else {"state": result}
    print(json.dumps({"provider": args.provider, **report}))
    return 1 if report["state"] == "private_tool_fixtures_incomplete" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailed as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
