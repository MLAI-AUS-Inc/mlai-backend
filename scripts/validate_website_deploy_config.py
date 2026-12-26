#!/usr/bin/env python3
"""Validate the exact migration approval before deployment."""

import os
import re
import sys


APPROVAL = "APPROVED_MIGRATION_PLAN_SHA256"


def validate_single(key, value):
    """Accept one canonical single-line value; an empty one clears old state."""
    if not isinstance(value, str) or "\n" in value or "\r" in value:
        raise ValueError(f"{key} must be a single-line value")
    if key != APPROVAL:
        raise ValueError("Unsupported website deployment key")
    if value and not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"{APPROVAL} must be an exact lowercase SHA-256")


def validate(environment):
    """Default to no migration approval."""
    validate_single(APPROVAL, environment.get(APPROVAL, ""))


def canonical_migration_plan(raw):
    """Keep every planned operation, excluding environment-specific import logs."""
    lines = raw.splitlines()
    headers = [index for index, line in enumerate(lines) if line == "Planned operations:"]
    if len(headers) != 1:
        raise ValueError("Migration output must contain one exact planned-operations header")
    return "\n".join(lines[headers[0]:]).rstrip("\n")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--stdin":
            validate_single(sys.argv[2], sys.stdin.read())
        elif sys.argv[1:] == ["--migration-plan"]:
            sys.stdout.write(canonical_migration_plan(sys.stdin.read()))
        elif len(sys.argv) == 1:
            validate(dict(os.environ))
        else:
            raise ValueError("Use no arguments, --migration-plan, or --stdin with a configuration key")
    except ValueError as error:
        raise SystemExit(str(error)) from error
