"""Inspect a dedicated Beeper Server pilot. No effect on MLAI provider availability."""
import argparse
import http.client
import json
import os
import sys
from urllib.parse import quote, urlencode


# Match the product labels on Beeper's bridge catalog, then use the returned
# bridge and account IDs for all further lookups. Never match a bot by chat title.
PROVIDERS = {
    "grok-bot": {"Grok Bot", "Grok Bots"},
    "meta-muse": {"Muse", "Meta Muse"},
}
MAX_BODY = 4 * 1024 * 1024


class ProbeError(Exception):
    pass


class AuthorisationRequired(ProbeError):
    pass


def read_local(port, path, token=None):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        client.request("GET", path, headers=headers)
        response = client.getresponse()
        if response.status in (401, 403):
            raise AuthorisationRequired("Authorisation is required for the Beeper QA API")
        if response.status != 200:
            raise ProbeError(f"Beeper returned HTTP {response.status}")
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise ProbeError("Beeper response exceeds the probe limit")
        return json.loads(body)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise ProbeError("Could not read a valid response from Beeper") from exc
    finally:
        client.close()


def items(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ProbeError("Beeper returned an invalid inventory")
    rows = payload["items"]
    if any(not isinstance(row, dict) for row in rows):
        raise ProbeError("Beeper returned an invalid inventory item")
    return rows


def chat_totals(read, account):
    counts = {"direct": 0, "group": 0, "merged": 0, "read_only": 0}
    cursor = None
    seen_cursors, seen_chats = set(), set()
    for _ in range(50):
        query = {"accountIDs": account, "limit": 50}
        if cursor:
            query.update(cursor=cursor, direction="before")
        page = read("/v1/chats?" + urlencode(query))
        for chat in items(page):
            identity = chat.get("id")
            if (chat.get("accountID") != account or not isinstance(identity, str)
                    or not identity or chat.get("type") not in {"single", "group"}):
                raise ProbeError("Unscoped or invalid Beeper chat")
            if identity in seen_chats:
                continue
            seen_chats.add(identity)
            if chat.get("merge") is not None:
                counts["merged"] += 1
            else:
                counts["direct" if chat["type"] == "single" else "group"] += 1
                counts["read_only"] += chat.get("isReadOnly") is True
        if page.get("hasMore") is False:
            return counts
        cursor = page.get("oldestCursor")
        if (page.get("hasMore") is not True or not isinstance(cursor, str)
                or not cursor or cursor in seen_cursors):
            raise ProbeError("Cannot verify the complete Beeper inventory")
        seen_cursors.add(cursor)
    raise ProbeError("Beeper inventory exceeded the pagination limit")


def inventory(read, provider):
    matches = [b for b in items(read("/v1/bridges")) if b.get("displayName") in PROVIDERS[provider]]
    if not matches:
        return {"state": "bridge_unavailable"}
    if len(matches) != 1:
        raise ProbeError("Ambiguous provider bridge in this pilot")
    bridge = matches[0]
    bridge_id, bridge_type = bridge.get("id"), bridge.get("type")
    accounts = bridge.get("accounts")
    if (not all(isinstance(x, str) and x for x in (bridge_id, bridge_type))
            or not isinstance(accounts, list) or not all(isinstance(a, dict) for a in accounts)):
        raise ProbeError("Invalid account inventory")
    flows = items(read("/v1/bridges/" + quote(bridge_id, safe="") + "/login-flows"))
    result = {"state": "no_connected_account", "login_flows": len(flows), "connected": []}
    seen = set()
    for account in accounts:
        if account.get("status") != "connected":
            continue
        identity, owner = account.get("accountID"), account.get("bridge")
        if (not isinstance(identity, str) or not identity or identity in seen
                or not isinstance(owner, dict) or owner.get("id") != bridge_id
                or owner.get("type") != bridge_type or owner.get("provider") != bridge.get("provider")):
            raise ProbeError("Ambiguous account ownership")
        seen.add(identity)
        result["connected"].append(chat_totals(read, identity))
    if result["connected"]:
        result["state"] = "inventory_available"
    return result


def check(port, provider, token):
    try:
        setup = read_local(port, "/v1/app/setup", token)
    except AuthorisationRequired:
        return {"state": "qa_api_authorisation_required"}
    if not isinstance(setup, dict) or not isinstance(setup.get("state"), str):
        raise ProbeError("Beeper returned an invalid setup state")
    if setup["state"] == "needs-login":
        return {"state": "qa_sign_in_required"}
    if setup["state"] != "ready":
        return {"state": "qa_setup_incomplete"}
    if not token:
        return {"state": "qa_api_authorisation_required"}
    return inventory(lambda path: read_local(port, path, token), provider)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=PROVIDERS)
    parser.add_argument("--port", type=int, default=26473, help="dedicated QA server loopback port")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid TCP port")
    result = check(args.port, args.provider, os.environ.get("BEEPER_QA_READ_TOKEN"))
    print(json.dumps({"provider": args.provider, **result}, sort_keys=True))
    return 0 if result["state"] == "inventory_available" else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ProbeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
