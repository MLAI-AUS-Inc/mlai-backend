#!/usr/bin/env python3
"""Verify effective Compose configuration and fence changes to live database endpoints."""

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mlai.database_topology import endpoint, validate_external


def json_output(command, **kwargs):
    return json.loads(subprocess.check_output(command, **kwargs))


BASE = "docker-compose.yml"
EXTERNAL = "docker-compose.external-db.yml"
WEB_SLOTS = {"web", "web-candidate"}


def compose_files(directory, configured, separator):
    if separator != ":":
        raise ValueError("Production COMPOSE_FILE must use colon-separated paths")
    entries = configured.split(":")
    if any(not entry or entry == "-" for entry in entries):
        raise ValueError("Invalid empty or stdin entry in production COMPOSE_FILE")
    files = [directory / entry for entry in entries]
    resolved = [file.resolve() for file in files]
    base, external = ((directory / name).resolve() for name in (BASE, EXTERNAL))
    if resolved[0] != base or files[0].parent.resolve() != directory.resolve() or len(set(resolved)) != len(files):
        raise ValueError("Production COMPOSE_FILE must start with the project base and contain unique files")
    if any(file.name in (BASE, EXTERNAL) for file in resolved[1:] if file != external):
        raise ValueError("Production COMPOSE_FILE contains a misplaced project or database file")
    if external in resolved and resolved[-1] != external:
        raise ValueError("The external database file must be last in production COMPOSE_FILE")
    return files


def compose_config(files, *, canonical_project=False):
    flags = [part for file in files for part in ("-f", str(file))]
    # Resolve the canonical project from the tracked file and directory, independently
    # of a name overridden in the environment. A different name would hide running writers.
    env = {**os.environ, "COMPOSE_PROJECT_NAME": ""} if canonical_project else None
    return json_output(["docker", "compose", *flags, "--profile", "*", "config", "--format", "json"], env=env)


def protected_service(name, service):
    if name not in WEB_SLOTS:
        return service
    # The host may pin web slot images and tune request timeouts. All other
    # fields, including profile, command, credentials, mounts and DB settings, stay canonical.
    protected = dict(service)
    protected.pop("image", None)
    protected["environment"] = {k: v for k, v in service.get("environment", {}).items() if k != "GUNICORN_TIMEOUT"}
    return protected


def validate_overrides(reference, config):
    if reference.keys() != config.keys() or any(
        config[key] != value for key, value in reference.items() if key != "services"
    ) or reference["services"].keys() != config["services"].keys():
        raise ValueError("Compose override changes project resources or service inventory")
    for name, expected in reference["services"].items():
        if protected_service(name, config["services"][name]) != protected_service(name, expected):
            raise ValueError(f"Compose override changes protected {name} configuration")


def effective_config():
    # Ask the same CLI to resolve dotenv and shell precedence. Its output contains secrets.
    raw = subprocess.check_output(["docker", "compose", "config", "--environment"], text=True)
    options = dict(line.split("=", 1) for line in raw.splitlines()
                   if line.startswith(("COMPOSE_FILE=", "COMPOSE_PATH_SEPARATOR=")))
    directory = Path.cwd()
    files = compose_files(directory, options.get("COMPOSE_FILE", BASE), options.get("COMPOSE_PATH_SEPARATOR", ":"))
    base = files[0]
    managed = files[-1].resolve() == (directory / EXTERNAL).resolve()
    normal = files[1:-1] if managed else files[1:]
    canonical = compose_config([base], canonical_project=True)
    # Check each prefix so a later overlay cannot hide changes to the database or project.
    for end in range(1, len(normal) + 1):
        validate_overrides(canonical, compose_config([base, *normal[:end]]))
    if managed:
        canonical = compose_config([base, files[-1]], canonical_project=True)
    config = compose_config([])  # Includes implicit overrides when COMPOSE_FILE is absent.
    validate_overrides(canonical, config)
    return config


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
    config = effective_config()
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
