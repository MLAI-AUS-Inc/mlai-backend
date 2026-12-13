"""Preview or apply exactly one approved Chat or private Slack membership change."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

from .binding import ReviewRequired, encoded, require, signing_key
from .membership_relay import OwnerRelay
from .membership_review import Review
from .membership_slack import MembershipSync
from .slack import _client, _directory
from .slack_channels import lock_receipts


def run(args):
    review, approval, extra = Review.load(args.review, args.organization, args.actor)
    owner = OwnerRelay(review, signing_key(review.device, args.key_file))
    if review.action == "chat":
        require(not args.token_file, "Chat never needs Slack credentials.")
        with lock_receipts(args.receipts):
            plan = owner.plan()
            if args.apply_sha256 is None:
                return {
                    "preview": True,
                    "scope_team": plan["scope_team"],
                    "update_access": any(c["kind"] == 44005 for c in plan["commands"]),
                    "invite": sum(c["kind"] == 9000 for c in plan["commands"]),
                    "people": len(review.people),
                    "plan_sha256": hashlib.sha256(encoded(plan)).hexdigest(),
                }
            return owner.apply(plan, args.apply_sha256)
    require(args.token_file, "Use the dedicated workspace bot for a Slack preview.")
    # Bind the receipt to the complete action, including pinned channel/removals.
    approval = replace(approval, digest=review.digest)
    sync = MembershipSync(owner, approval, _client(args.token_file), args.receipts, **_directory())
    return sync.reconcile(extra, args.apply_sha256)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("review", "key-file", "receipts"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("organization", "actor"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--apply-sha256", help="Only the exact, reviewed preview digest can be applied.")
    try:
        print(json.dumps(run(parser.parse_args(argv)), sort_keys=True))
        return 0
    except ReviewRequired as error:
        print(str(error), file=sys.stderr)
    except Exception:  # noqa: BLE001 -- never print keys, Slack responses, identities or private data
        print("Check approved files, current access and private receipts before retry.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
