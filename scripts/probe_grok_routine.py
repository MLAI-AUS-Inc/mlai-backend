"""Trigger one synthetic run using a test routine created in the owner's existing Grok Bot."""

import argparse
from getpass import getpass
from http.client import HTTPException, HTTPSConnection
import json
import secrets
import sys
from urllib.parse import urlsplit


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    if not sys.stdin.isatty():
        print("Run interactively with the test bot's Webhook panel open.")
        return 2
    try:
        address = getpass("Paste the routine's POST to URL (hidden): ")
        parts = urlsplit(address)
        host = parts.hostname
        valid = (address.isascii() and all(32 < ord(char) < 127 for char in address)
                 and parts.scheme == "https" and host and parts.port in (None, 443)
                 and parts.username is None and parts.password is None and not parts.fragment)
        if not valid:
            raise ValueError
    except ValueError:
        print("Use the HTTPS URL from the private test bot's Webhook panel.")
        return 2
    print(f"Destination: {host}. Check this host against the same Webhook panel.")
    key = getpass("Paste the key from that panel to send once (hidden; Enter to cancel): ")
    if not key or not key.isascii() or any(not 32 < ord(char) < 127 for char in key):
        print("No request sent.")
        return 2
    marker = "MLAI-GROK-" + secrets.token_hex(12)
    print(f"Expected reply in the test bot's native conversation: {marker}", flush=True)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    client = HTTPSConnection(host, timeout=20)
    try:
        client.request("POST", path, json.dumps({"marker": marker}), {
            "Authorization": "Bearer " + key, "Content-Type": "application/json",
        })
        status = client.getresponse().status
    except (OSError, HTTPException):
        print("Run status unknown. Check the routine's run history before retrying.")
        return 1
    finally:
        client.close()
    if status != 200:
        print(f"HTTP {status}. Run acceptance unconfirmed.")
        return 1
    print("HTTP 200. Run accepted. Check the exact reply in the test bot's native chat.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
