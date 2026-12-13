"""Local-only command for explicitly authorized Projects rehearsals. Prints counts only."""

import argparse
import json
import sys

from .binding import ReviewRequired, decoded, private_file, require
from .pilot import Pilot, write_private


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binding", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--refs", required=True)
    parser.add_argument("--organization", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--output", help="New file inside a private 0700 directory.")
    commands = parser.add_subparsers(required=True, dest="command")
    commands.add_parser("inventory")
    rooms = commands.add_parser("rooms")
    rooms.add_argument("--export", required=True)
    rooms.add_argument("--sha256", required=True)
    commands.add_parser("replay").add_argument("--previous", help="Previous complete replay output.")
    commands.add_parser("write").add_argument("--request", required=True, help="Private JSON request file.")
    preview = commands.add_parser("preview")
    preview.add_argument("scope", choices=["studio", "roo", "pulse", "memory"])
    preview.add_argument("--source", required=True, choices=["linear", "plane"])
    preview.add_argument("--project", required=True, help="Original external project UUID.")
    preview.add_argument("--start", type=int)
    preview.add_argument("--end", type=int)
    preview.add_argument("--month-end", help="Private Studio hours and linear_ids JSON file.")
    args = parser.parse_args(argv)
    try:
        pilot = Pilot(organization=args.organization, actor=args.actor, binding_path=args.binding,
                      key_path=args.key_file, refs_path=args.refs)
        if args.command == "write":
            # A committed request must not look like a failed write because a report path exists.
            require(not args.output, "Inspect the automatic private receipt for writes.")
            result = pilot.write(decoded(private_file(args.request, 1024 * 1024)))
            summary = {"confirmed_version": result["version"]}
        elif args.command == "rooms":
            result = pilot.rooms(private_file(args.export, 16 * 1024 * 1024), args.sha256)
            summary = {"matched_discussions": len(result["rooms"])}
        elif args.command == "preview":
            month = decoded(private_file(args.month_end, 16 * 1024 * 1024)) if args.month_end else None
            result = pilot.preview(args.scope, args.source, args.project,
                                   start=args.start, end=args.end, month_end=month)
            summary = {name: len(value) for name, value in result.items() if isinstance(value, list)}
        elif args.command == "replay":
            previous = decoded(private_file(args.previous, 64 * 1024 * 1024)) if args.previous else None
            result = pilot.replay(previous["checkpoint"] if args.previous else None)
            summary = {"unconsumed_changes": len(result["changes"])}
        else:
            result = summary = pilot.inventory()
        if args.output:
            write_private(args.output, result)
        print(json.dumps(summary, sort_keys=True))
        return 0
    except ReviewRequired as error:
        print(str(error), file=sys.stderr)
    except (OSError, KeyError, TypeError, OverflowError, ValueError):
        print("Check private files and trial data. Review receipts before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
