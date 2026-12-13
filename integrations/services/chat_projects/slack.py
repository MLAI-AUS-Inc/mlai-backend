"""Review one native project and optionally apply an approved private Slack action."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from slack_sdk import WebClient

from .binding import Binding, ReviewRequired, private_file, require
from .slack_channels import ProjectSlack
from .slack_review import Approval, ProjectReader


def _directory():
    """Load the backend's active, verified account directory only for a separately approved apply."""
    import django

    require(
        os.environ.get("DJANGO_SETTINGS_MODULE") == "mlai.settings",
        "Configure the backend read-only identity directory for an approved apply.",
    )
    django.setup()
    from integrations.services.community_bridge.identity import (
        community_account_for_key,
        verified_identity_for_buzz,
    )

    return {"resolve": verified_identity_for_buzz, "account": community_account_for_key}


def _client(token_file):
    token = private_file(token_file, 4096).decode("ascii").strip()
    require(
        token.startswith("xoxb-") and not any(char.isspace() for char in token),
        "Use a dedicated Slack bot credential.",
    )
    logger = logging.getLogger("projects.operator")
    logger.disabled = True
    return WebClient(token=token, timeout=15, retry_handlers=[], logger=logger)


def run(args):
    binding = Binding.load(args.binding)
    binding.check(args.organization, args.actor, "rooms")
    approval = Approval.read(binding, private_file(args.approval, 1024 * 1024), Path(args.approval).parent)
    reader = ProjectReader(binding, binding.signing_key(args.key_file))
    reader.check(approval)
    if args.report_id is not None:
        reader.report(approval, args.report_id)
    if args.apply_sha256 is None:
        require(not args.token_file, "A preview does not use a Slack credential.")
        return {
            "preview": True,
            "people": len(approval.members),
            "reports": int(args.report_id is not None),
            "approval_sha256": approval.digest,
        }
    require(
        os.environ.get("MLAI_CHAT_PROJECTS_SLACK_APPLY") == "1"
        and args.apply_sha256 == approval.digest
        and args.receipts
        and args.token_file,
        "Slack disabled, missing private files or approval digest changed.",
    )
    client = _client(args.token_file)
    try:
        service = ProjectSlack(reader, approval, client, args.receipts, **_directory())
        return service.notify(args.report_id) if args.report_id is not None else service.provision()
    except ReviewRequired:
        raise
    except Exception:  # noqa: BLE001 -- sanitize all private directory errors at this CLI boundary
        # Backend connection and SDK errors may contain credentials or private directory values.
        raise ReviewRequired("Verify the identity directory, access and receipts before retry.") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("binding", "key-file", "organization", "actor", "approval"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument(
        "--report-id", help="Deliver this verified 44010 to the lead instead of provisioning."
    )
    parser.add_argument(
        "--apply-sha256", help="Exact approved file digest. Otherwise only the trial relay is read."
    )
    parser.add_argument(
        "--receipts", help="Stable private directory, shared by all grants for this deployment."
    )
    parser.add_argument("--token-file", help="Dedicated approved bot token in a private file. Apply only.")
    try:
        print(json.dumps(run(parser.parse_args(argv)), sort_keys=True))
        return 0
    except ReviewRequired as error:
        print(str(error), file=sys.stderr)
    except (OSError, AttributeError, KeyError, TypeError, OverflowError, ValueError):
        print("Check private files, current access and Slack receipts before retry.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
