#!/usr/bin/env python3
"""Verify effective Compose configuration and fence changes to live database endpoints."""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mlai.database_topology import endpoint, validate_external


def json_output(command):
    return json.loads(subprocess.check_output(command))


def validate_services(config):
    services = config["services"]
    mode = "local" if "db" in services else "external"
    target = None
    if "web" not in services:
        raise ValueError("Backend web service missing from Compose")
    for name, service in services.items():
        if name == "db":
            continue
        env = service.get("environment", {})
        current = endpoint(env.get("DATABASE_URL", ""))
        if mode != env.get("MLAI_DATABASE_MODE", "local"):
            raise ValueError(f"{name} database mode conflicts with its Compose topology")
        if mode == "external":
            validate_external(env)
            if not any(item["source"] == "backend_postgres_ca" for item in service.get("secrets", [])):
                raise ValueError(f"{name} does not mount the managed database CA")
        elif current[0] != "db":
            raise ValueError(f"{name} requires the external Compose file for a remote database")
        if target is not None and current != target:
            raise ValueError(f"{name} connects to a different database than other services")
        target = current
    return mode, target


def check_running(config, target):
    # Inspect only the effective environment of project containers, in memory. No DSNs in logs or argv.
    project = config["name"]
    ids = subprocess.check_output(["docker", "ps", "-q", "--filter",
                                   f"label=com.docker.compose.project={project}"], text=True).split()
    if not ids:
        return
    for container in json_output(["docker", "inspect", *ids]):
        spec = container["Config"]
        if spec["Labels"].get("com.docker.compose.service") == "db":
            continue
        env = dict(entry.split("=", 1) for entry in spec["Env"] if "=" in entry)
        if endpoint(env.get("DATABASE_URL", "")) != target:
            raise ValueError("Running backend clients use a different database. Fence all writers before cutover")


def main():
    config = json_output(["docker", "compose", "--profile", "*", "config", "--format", "json"])
    mode, target = validate_services(config)
    if mode == "external" and not Path(config["secrets"]["backend_postgres_ca"]["file"]).is_file():
        raise ValueError("Managed PostgreSQL provider CA file is missing")
    check_running(config, target)
    print(mode)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, subprocess.CalledProcessError) as exc:
        # Compose and inspect receive no secret arguments. A JSON parse error only reports its location.
        sys.exit(str(exc))
