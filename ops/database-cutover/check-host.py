#!/usr/bin/env python3
"""Read-only checks on the backend host while the operator's cutover hold is active."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

HOLD = Path("/etc/mlai/postgres/cutover-in-progress")


def check_config(config, project):
    if config.get("name") != project:
        raise ValueError("The active Compose project does not match the intended backend project")
    web = config["services"]["web"]["environment"]
    if str(web.get("RUN_MIGRATIONS_ON_START")) != "0":
        raise ValueError("Web startup must explicitly disable migrations")
    for service, spec in config["services"].items():
        if service == "db":
            continue
        env = spec.get("environment", {})
        if env.get("RUN_MIGRATIONS_ON_START", "0") != "0" or env.get("APPROVED_MIGRATION_PLAN_SHA256"):
            raise ValueError(f"{service} permits schema changes; clear migration authority before cutover")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="mlai-backend")
    args = parser.parse_args()
    if not HOLD.is_file():
        sys.exit("The operator's persistent database cutover hold is missing")
    config = json.loads(subprocess.check_output(["docker", "compose", "--profile", "*", "config", "--format", "json"]))
    check_config(config, args.project)
    services = subprocess.check_output([
        "docker", "ps", "--filter", f"label=com.docker.compose.project={args.project}",
        "--format", '{{.Label "com.docker.compose.service"}}'
    ], text=True).splitlines()
    if any(service != "db" for service in services):
        sys.exit("Backend project clients are still running. Stop all managed and one-off writers.")
    print("Host hold present; no running project clients; application schema changes disabled.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
