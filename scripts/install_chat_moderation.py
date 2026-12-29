"""Validate and atomically replace the optional web-only Slack moderation grant."""

import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile


KEYS = (
    "SLACK_CHAT_MODERATION_CHANNEL_IDS", "SLACK_CHAT_MODERATION_APP_ID",
    "SLACK_CHAT_MODERATION_USER_ID", "SLACK_CHAT_MODERATION_USER_TOKEN",
)


def configuration(env):
    """Clearing the allowlist removes even a previously installed credential."""
    values = {key: env.get(key, "") for key in KEYS}
    channels, app, actor, token = values.values()
    if channels == "":
        return dict.fromkeys(KEYS, "")
    if (len(channels) > 25000 or not re.fullmatch(r"[A-Z0-9, \t]+", channels)
            or len(channels.split(",")) > 1000
            or not all(re.fullmatch(r"C[A-Z0-9]{2,23}", item.strip()) for item in channels.split(","))):
        raise ValueError("Invalid Slack moderation channel list")
    if (not re.fullmatch(r"A[A-Z0-9]{1,99}", app) or not re.fullmatch(r"[UW][A-Z0-9]{1,99}", actor)
            or not re.fullmatch(r"(?:xoxe\.)?xoxp-[A-Za-z0-9_-]{27,2048}", token)):
        raise ValueError("Invalid Slack moderation identity or token")
    return values


def install(config, path):
    """Accept only the four expected fields over the SSH pipe, never in arguments."""
    values = json.loads(config)
    if (not isinstance(values, dict) or set(values) != set(KEYS)
            or not all(isinstance(v, str) for v in values.values())):
        raise ValueError("Invalid Slack moderation payload")
    contents = "".join(f"{key}={value}\n" for key, value in configuration(values).items())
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
        if sys.argv[1:] == ["--validate"]:
            configuration(os.environ)
        elif sys.argv[1:] == ["--pipe"] and not sys.stdout.isatty():
            json.dump(configuration(os.environ), sys.stdout)
        elif sys.argv[1:] == ["--install"]:
            install(sys.stdin.read(), Path("/etc/mlai/chat-moderation/runtime.env"))
        else:
            sys.exit("Expected --validate, --pipe or --install.")
    except (OSError, TypeError, ValueError):
        sys.exit("Invalid Slack moderation configuration. Check the channel IDs, user, app and user token.")
