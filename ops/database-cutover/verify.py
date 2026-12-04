#!/usr/bin/env python3
"""Capture offline PostgreSQL inventory and compare private, complete receipts."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def read_receipt(path):
    rows = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            kind, name, value = json.loads(line)
            key = (kind, *name)
            if key in rows:
                raise ValueError("Duplicate record in inventory")
            if not rows and (key != ("header",) or value != 1):
                raise ValueError("Missing inventory header")
            rows[key] = value
    if not rows or next(reversed(rows)) != ("complete",) or rows[("complete",)] != 1:
        raise ValueError("Incomplete inventory")
    for key, value in rows.items():
        if key[0] == "relation":
            kind = value[0]
            if kind == "f":
                raise ValueError(f"Foreign table requires a separate recovery plan: {key[1:]}")
            if kind in ("r", "p", "m") and ("row count", *key[1:]) not in rows:
                raise ValueError("Missing exact table count")
            if kind == "S" and ("sequence state", *key[1:]) not in rows:
                raise ValueError("Missing exact sequence state")
        if key[0] == "index" and not all(value.get(flag) is True for flag in ("valid", "ready", "live")):
            raise ValueError(f"Invalid, unready or non-live index: {key[1:]}")
    if not any(key[0] == "row count" for key in rows):
        raise ValueError("No application tables in inventory")
    return rows


def psql(sql_file, command, output):
    if not command:
        command = ["psql"]
    with (HERE / sql_file).open("rb") as script:
        subprocess.run([*command, "-XqAtw", "-v", "ON_ERROR_STOP=1"], stdin=script, stdout=output, check=True)


def capture(path, command):
    if path.exists():
        raise ValueError("Choose a new receipt path")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".cutover-", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with temporary.open("wb") as stream:
            psql("capture.sql", command, stream)
        rows = read_receipt(temporary)
        os.link(temporary, path)  # Atomic publication; a concurrent run cannot overwrite an operator receipt.
        print(f"Captured {len(rows) - 2} inventory objects")
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    take = commands.add_parser("capture")
    take.add_argument("output", type=Path)
    take.add_argument("psql", nargs=argparse.REMAINDER, help="psql launcher; use a private service file for credentials")
    fence = commands.add_parser("check-fence")
    fence.add_argument("psql", nargs=argparse.REMAINDER)
    compare = commands.add_parser("compare")
    compare.add_argument("source", type=Path)
    compare.add_argument("target", type=Path)
    args = parser.parse_args()
    if args.action == "compare":
        if args.source.samefile(args.target):
            raise ValueError("Supply separately captured source and target receipts")
        source, target = read_receipt(args.source), read_receipt(args.target)
        for receipt in (source, target):
            receipt.pop(("provenance",), None)
        differences = [key for key in sorted(source.keys() | target.keys()) if key not in source or
                       key not in target or source[key] != target[key]]
        for key in differences:
            category = "changed" if key in source and key in target else ("source only" if key in source else "target only")
            print(category, json.dumps(key))
        if differences:
            raise ValueError(f"{len(differences)} differences; keep writers fenced")
        print(f"Parity verified for {len(source) - 2} inventory objects")
        return
    command = args.psql[1:] if args.psql[:1] == ["--"] else args.psql
    if args.action == "capture":
        capture(args.output, command)
        return
    with tempfile.TemporaryFile() as output:
        psql("fence.sql", command, output)
        output.seek(0)
        counts = json.load(output)
    print(json.dumps(counts, sort_keys=True))
    if set(counts) != {"other_sessions", "prepared_transactions", "enabled_subscriptions"} or any(counts.values()):
        raise ValueError("Database still has sessions, subscriptions or prepared work")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"psql failed with exit status {exc.returncode}")
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
