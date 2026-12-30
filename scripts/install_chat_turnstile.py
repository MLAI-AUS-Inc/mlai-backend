"""Atomically install web-only Turnstile configuration from the deploy SSH pipe."""

from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode


def validate_secret(secret):
    """Require Siteverify to reject the synthetic proof, not the credential."""
    connection = HTTPSConnection("challenges.cloudflare.com", timeout=8)
    try:
        connection.request(
            "POST", "/turnstile/v0/siteverify",
            urlencode({"secret": secret, "response": "XXXX.DUMMY.TOKEN.XXXX"}),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        response = connection.getresponse()
        if response.status == 200:
            result = json.loads(response.read())
            if (isinstance(result, dict) and result.get("success") is False
                    and result.get("error-codes") == ["invalid-input-response"]):
                return
    finally:
        connection.close()
    raise ValueError("Turnstile preflight failed")


def install(config, path):
    """Keep the current file untouched on a failed validation or incomplete write."""
    mode, site, secret = config.splitlines()
    if mode == "off":
        contents = "COMMUNITY_CHAT_TURNSTILE_ENABLED=false\n"
    elif mode in ("native-signin", "strict"):
        if not (re.fullmatch(r"0x[A-Za-z0-9_-]{16,100}", site)
                and re.fullmatch(r"0x[A-Za-z0-9_-]{30,100}", secret) and site != secret):
            raise ValueError("Missing or invalid production Turnstile configuration")
        contents = (
            "COMMUNITY_CHAT_TURNSTILE_ENABLED=true\n"
            f"COMMUNITY_CHAT_TURNSTILE_LEGACY_NATIVE_SIGNIN={str(mode == 'native-signin').lower()}\n"
            "TURNSTILE_HOSTNAMES=api.mlai.au\n"
            f"TURNSTILE_SITE_KEY={site}\nTURNSTILE_SECRET={secret}\n"
        )
    else:
        raise ValueError("Unknown Turnstile rollout mode")
    if path.exists() and path.read_text() == contents:
        return
    if mode != "off":
        validate_secret(secret)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        try:
            stream.write(contents)
            stream.flush()
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        install(sys.stdin.read(), Path("/etc/mlai/chat-turnstile/runtime.env"))
    except Exception:
        sys.exit("Chat Turnstile configuration or Siteverify preflight failed. Check the rollout mode and keys.")
