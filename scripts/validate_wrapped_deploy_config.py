#!/usr/bin/env python3
"""Validate the MLAI Wrapped automatic-show settings before production mutation.

A release carries the shows switch, the shared media-intel connection and the
approved Australian pins (workspace, origins and bucket). Every setting is optional: an empty value
keeps whatever the host's ``.env`` already holds, so a release never switches
automatic shows on, or clears a working connection, by omission. Errors never
echo a value, because the access token travels through the same checks.
"""

from __future__ import annotations

import os
import re
import sys


SWITCH = "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED"
BASE_URL = "MEDIA_INTEL_BASE_URL"
WORKSPACE = "MEDIA_INTEL_WORKSPACE_ID"
AU_WORKSPACE = "COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE"
AU_ORIGINS = "COMMUNITY_CHAT_WRAPPED_AU_ORIGINS"
AU_BUCKET = "COMMUNITY_CHAT_WRAPPED_AU_BUCKET"
ACCESS_TOKEN = "MEDIA_INTEL_ACCESS_TOKEN"
# Not carried by a release: deploy.sh pins it for the host.
BACKEND_URL = "DEFAULT_BACKEND_URL"

# Repository variables, installed by scripts/upsert_env_value_from_stdin.sh.
VALUE_KEYS = (SWITCH, BASE_URL, WORKSPACE, AU_WORKSPACE, AU_ORIGINS, AU_BUCKET)
# Repository secret, installed by scripts/upsert_env_secret_from_stdin.sh.
SECRET_KEYS = (ACCESS_TOKEN,)
KEYS = VALUE_KEYS + SECRET_KEYS

# The origin form community_chat.media_intel_shows.approved_matcher accepts:
# no path (the client appends /api/mcp), no trailing slash, no credentials.
_ORIGIN = re.compile(r"https://[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?")
# The bucket name form community_chat.wrapped_storage accepts.
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_WORKSPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# media-intel personal access tokens are mi_pat_ plus 32 random bytes, base64url.
_TOKEN = re.compile(r"mi_pat_[A-Za-z0-9_-]{32,256}={0,2}")


def validate_single(key: str, value: str, *, optional: bool = False) -> None:
    """Validate one setting; an empty value is accepted only when optional."""
    if value == "":
        if optional:
            return
        raise ValueError(f"{key} must not be empty")
    if key == SWITCH:
        if value not in ("true", "false"):
            raise ValueError(f"{key} must be true or false")
    elif key == BASE_URL:
        if not _ORIGIN.fullmatch(value):
            raise ValueError(f"{key} must be a lowercase HTTPS origin with no path or trailing slash")
    elif key == AU_ORIGINS:
        origins = value.split(",")
        if len(origins) not in (2, 3) or not all(_ORIGIN.fullmatch(origin) for origin in origins):
            raise ValueError(f"{key} must be 2 or 3 comma-separated lowercase HTTPS origins with no path or spaces")
    elif key == AU_BUCKET:
        if not _BUCKET.fullmatch(value):
            raise ValueError(f"{key} must be a GCS bucket name")
    elif key in (WORKSPACE, AU_WORKSPACE):
        if not _WORKSPACE.fullmatch(value):
            raise ValueError(f"{key} must be a media-intel workspace ID")
    elif key == ACCESS_TOKEN:
        if not _TOKEN.fullmatch(value):
            raise ValueError(f"{key} must be a media-intel personal access token (mi_pat_...)")
    else:
        raise ValueError("Unsupported Wrapped configuration key")


def validate(environment: dict[str, str]) -> None:
    """Validate every Wrapped setting a release may carry, and how they fit together."""
    values = {key: environment.get(key, "") for key in KEYS}
    for key, value in values.items():
        validate_single(key, value, optional=True)
    # Live capture is approved only when the pin names the connection's own
    # workspace, so the two travel together.
    if (values[WORKSPACE] or values[AU_WORKSPACE]) and values[WORKSPACE] != values[AU_WORKSPACE]:
        raise ValueError(f"{AU_WORKSPACE} must be set together with, and equal to, {WORKSPACE}")
    # Shows reach only the approved matcher, the second pinned origin, so a new
    # connection origin and its pin travel together.
    if (values[BASE_URL] or values[AU_ORIGINS]) and values[AU_ORIGINS].split(",")[1:2] != [values[BASE_URL]]:
        raise ValueError(f"{AU_ORIGINS} must be set together with {BASE_URL}, and its second origin must equal it")
    if values[AU_ORIGINS] and values[AU_ORIGINS].split(",")[0] != environment.get(BACKEND_URL, ""):
        raise ValueError(f"The first {AU_ORIGINS} origin must equal the deployed {BACKEND_URL}")
    # The release that turns automatic shows on carries the connection and pins they use.
    if values[SWITCH] == "true":
        missing = [key for key in (BASE_URL, WORKSPACE, ACCESS_TOKEN, AU_ORIGINS, AU_BUCKET) if not values[key]]
        if missing:
            raise ValueError(f"{SWITCH}=true needs {', '.join(missing)} in the same release")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--stdin":
            validate_single(sys.argv[2], sys.stdin.read())
        elif len(sys.argv) == 1:
            validate(dict(os.environ))
        else:
            raise ValueError("Use no arguments, or --stdin with a configuration key")
    except ValueError as error:
        raise SystemExit(str(error)) from error
