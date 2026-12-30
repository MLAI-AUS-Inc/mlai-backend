#!/usr/bin/env python3
"""Validate the MLAI Wrapped automatic-show settings before production mutation.

A release carries the Wrapped master, live-capture, photo-upload and
automatic-show switches, the audience, the shared media-intel connection and the approved Australian pins
(workspace and origins). Finished videos stay in media-intel, so automatic
shows need no bucket: the Australian bucket setting is carried only so a host
keeps the pin for copies an earlier release made there. Every setting is
optional: an empty value keeps whatever the host's ``.env`` already holds, so
a release never switches Wrapped on or off, or clears a working connection, by
omission. Errors never
echo a value, because the access token travels through the same checks.

The backend uses a dedicated ``COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_*``
connection instead of the shared one whenever any of its fields is set on the
host (``community_chat.media_intel_shows._config``). deploy.sh reads the host's
dedicated origin and workspace, and only whether its token is present, into
the ``WRAPPED_HOST_DEDICATED_*`` variables before any write, so the pins are
checked against the connection the backend will actually select.
"""

from __future__ import annotations

import os
import re
import sys


MASTER = "COMMUNITY_CHAT_WRAPPED_ENABLED"
LIVE_CAPTURE = "COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED"
# Temporary: start from one uploaded selfie, with no camera check.
PHOTO_UPLOAD = "COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED"
AUDIENCE = "COMMUNITY_CHAT_WRAPPED_AUDIENCE"
SWITCH = "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED"
BASE_URL = "MEDIA_INTEL_BASE_URL"
WORKSPACE = "MEDIA_INTEL_WORKSPACE_ID"
AU_WORKSPACE = "COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE"
AU_ORIGINS = "COMMUNITY_CHAT_WRAPPED_AU_ORIGINS"
AU_BUCKET = "COMMUNITY_CHAT_WRAPPED_AU_BUCKET"
ACCESS_TOKEN = "MEDIA_INTEL_ACCESS_TOKEN"
# Not carried by a release: deploy.sh pins it for the host.
BACKEND_URL = "DEFAULT_BACKEND_URL"
# Read from the host by deploy.sh; never written by a release.
HOST_DEDICATED_BASE_URL = "WRAPPED_HOST_DEDICATED_BASE_URL"
HOST_DEDICATED_WORKSPACE = "WRAPPED_HOST_DEDICATED_WORKSPACE_ID"
HOST_DEDICATED_TOKEN_SET = "WRAPPED_HOST_DEDICATED_TOKEN_SET"

# Repository variables, installed by scripts/upsert_env_value_from_stdin.sh.
# The switches stay independent: none is derived from another.
SWITCH_KEYS = (MASTER, LIVE_CAPTURE, PHOTO_UPLOAD, SWITCH)
VALUE_KEYS = SWITCH_KEYS + (AUDIENCE, BASE_URL, WORKSPACE, AU_WORKSPACE, AU_ORIGINS, AU_BUCKET)
# The values mlai.settings accepts for the audience.
AUDIENCES = ("allowlist", "pilot", "members")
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
    if key in SWITCH_KEYS:
        if value not in ("true", "false"):
            raise ValueError(f"{key} must be true or false")
    elif key == AUDIENCE:
        if value not in AUDIENCES:
            raise ValueError(f"{key} must be allowlist, pilot or members")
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


def validate_values(environment: dict[str, str]) -> None:
    """Check each setting's own form; run before the host has been read."""
    for key in KEYS:
        validate_single(key, environment.get(key, ""), optional=True)


def _host_value(value: str) -> str:
    """A host .env value as the backend reads it: trimmed, one pair of quotes removed."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def _dedicated_connection(environment: dict[str, str]) -> tuple[str, str, bool]:
    return (_host_value(environment.get(HOST_DEDICATED_BASE_URL, "")).rstrip("/"),
            _host_value(environment.get(HOST_DEDICATED_WORKSPACE, "")),
            environment.get(HOST_DEDICATED_TOKEN_SET, "") == "1")


def validate(environment: dict[str, str]) -> None:
    """Validate every Wrapped setting a release may carry against the connection Wrapped will use."""
    validate_values(environment)
    values = {key: environment.get(key, "") for key in KEYS}
    origins = values[AU_ORIGINS].split(",") if values[AU_ORIGINS] else []
    if origins and origins[0] != environment.get(BACKEND_URL, ""):
        raise ValueError(f"The first {AU_ORIGINS} origin must equal the deployed {BACKEND_URL}")
    dedicated_base, dedicated_workspace, dedicated_token = _dedicated_connection(environment)
    if dedicated_base or dedicated_workspace or dedicated_token:
        _validate_against_dedicated(values, origins, dedicated_base, dedicated_workspace, dedicated_token)
        return
    # Live capture is approved only when the pin names the connection's own
    # workspace, so the two travel together.
    if (values[WORKSPACE] or values[AU_WORKSPACE]) and values[WORKSPACE] != values[AU_WORKSPACE]:
        raise ValueError(f"{AU_WORKSPACE} must be set together with, and equal to, {WORKSPACE}")
    # Shows reach only the approved matcher, the second pinned origin, so a new
    # connection origin and its pin travel together.
    if (values[BASE_URL] or origins) and origins[1:2] != [values[BASE_URL]]:
        raise ValueError(f"{AU_ORIGINS} must be set together with {BASE_URL}, and its second origin must equal it")
    # The release that turns automatic shows on carries the connection and pins they use.
    if values[SWITCH] == "true":
        missing = [key for key in (BASE_URL, WORKSPACE, ACCESS_TOKEN, AU_ORIGINS) if not values[key]]
        if missing:
            raise ValueError(f"{SWITCH}=true needs {', '.join(missing)} in the same release")


def _validate_against_dedicated(values, origins, base, workspace, token):
    """The host's dedicated connection wins, so the pins must describe it, never the shared one.

    The shared MEDIA_INTEL_* values then serve only the admin stat sheet
    exporter and may change on their own. A release never writes or clears
    the dedicated settings, so a conflicting pin would retarget new shows and
    withdrawals (cleanup_destination_changed); it stops before any write.
    """
    dedicated = "the host's dedicated COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_* connection"
    if values[SWITCH] == "true" or origins or values[AU_WORKSPACE]:
        if not (base and workspace and token):
            raise ValueError(f"Wrapped uses {dedicated}, which is incomplete. Complete or remove it on the host "
                             f"before a release sets the Australian pins or {SWITCH}=true")
    if origins and origins[1:2] != [base]:
        raise ValueError(f"The second {AU_ORIGINS} origin must equal the origin of {dedicated}, "
                         f"which Wrapped uses instead of {BASE_URL}")
    if values[AU_WORKSPACE] and values[AU_WORKSPACE] != workspace:
        raise ValueError(f"{AU_WORKSPACE} must equal the workspace of {dedicated}, "
                         f"which Wrapped uses instead of {WORKSPACE}")
    if values[SWITCH] == "true":
        missing = [key for key in (AU_WORKSPACE, AU_ORIGINS) if not values[key]]
        if missing:
            raise ValueError(f"{SWITCH}=true needs {', '.join(missing)} in the same release")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--stdin":
            validate_single(sys.argv[2], sys.stdin.read())
        elif sys.argv[1:] == ["--values-only"]:
            validate_values(dict(os.environ))
        elif len(sys.argv) == 1:
            validate(dict(os.environ))
        else:
            raise ValueError("Use no arguments, --values-only, or --stdin with a configuration key")
    except ValueError as error:
        raise SystemExit(str(error)) from error
