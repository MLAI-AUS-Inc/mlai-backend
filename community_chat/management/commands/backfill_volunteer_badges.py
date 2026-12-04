"""Reviewed badge backfill (02 §5.1). Dry run by default; never run by the scheduler.

    backfill_volunteer_badges --rules all|<id,...> --until <ISO ts> [--since <ISO ts>] [--out DIR]
    backfill_volunteer_badges --notify-owner --plan <file>
    backfill_volunteer_badges --apply --plan <file> --sha256 <hex> --reviewer-id <id> [--batch-size 200]

The dry run writes nothing to the database (it runs ``READ ONLY`` on
PostgreSQL) and writes three private files to ``--out``: the plan
(``badges-backfill-<UTC>.json``), the evidence CSV beside it and the dating
file (``dating-<UTC>.json``). stdout carries counts and the plan's sha256 only.
"""

import json
import os
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from community_chat.volunteer.badges import backfill


def _moment(value, name):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise CommandError(f"{name} must be an ISO timestamp") from None
    if timezone.is_naive(moment):
        raise CommandError(f"{name} must include a time zone")
    return moment


def _write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


class Command(BaseCommand):
    help = "Dry-run (default), notify the owner about, or apply a reviewed badge backfill plan."

    def add_arguments(self, parser):
        parser.add_argument("--rules", default="")
        parser.add_argument("--until")
        parser.add_argument("--since")
        parser.add_argument("--out", default="/tmp/badge-backfill/")
        parser.add_argument("--allow-short-shadow", default="")
        parser.add_argument("--plan", type=Path)
        parser.add_argument("--notify-owner", action="store_true")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--sha256")
        parser.add_argument("--reviewer-id", type=int)
        parser.add_argument("--batch-size", type=int, default=200)

    def handle(self, *args, **options):
        try:
            if options["apply"]:
                result = self._apply(options)
            elif options["notify_owner"]:
                result = self._notify(options)
            else:
                result = self._dry_run(options)
        except backfill.PlanError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(result, sort_keys=True))

    def _read_plan(self, options):
        if options["plan"] is None:
            raise CommandError("--plan is required")
        try:
            return options["plan"].read_bytes()
        except OSError:
            raise CommandError("Plan file unreadable") from None

    def _apply(self, options):
        if not options["sha256"] or options["reviewer_id"] is None:
            raise CommandError("--apply needs --plan, --sha256 and --reviewer-id")
        data = self._read_plan(options)
        plan = backfill.load_plan(data, sha256=options["sha256"])
        with backfill.read_only():
            proven = backfill.previously_applied_rules(plan, options["sha256"])
            rules = [rule for rule in backfill.resolve_rules(",".join(plan["rule_versions"])) if rule.id not in proven]
            self._check_shadow(rules, options, timezone.now())
        return backfill.apply_plan(data, sha256=options["sha256"], reviewer_id=options["reviewer_id"],
                                   batch_size=options["batch_size"])

    def _check_shadow(self, rules, options, now):
        allow = [part.strip() for part in options["allow_short_shadow"].split(",") if part.strip()]
        short = backfill.short_shadow(rules, now=now, allow=allow)
        if short:
            raise CommandError(f"Fewer than {backfill.SHADOW_DAYS} shadow days: {','.join(short)} "
                               "(name them in --allow-short-shadow to proceed)")


    def _notify(self, options):
        return backfill.notify_owner(self._read_plan(options))

    def _dry_run(self, options):
        now = timezone.now()
        if not options["until"]:
            raise CommandError("--until is required (a fixed time in the past)")
        until = _moment(options["until"], "--until")
        if until > now:
            raise CommandError("--until must not be later than now")
        since = _moment(options["since"], "--since") if options["since"] else None
        if since is not None and since >= until:
            raise CommandError("--since must be before --until")
        rules = backfill.resolve_rules(options["rules"])
        with backfill.read_only():
            self._check_shadow(rules, options, now)
            plan, dating, summary = backfill.build_plan(rules, until=until, since=since)
        data = backfill.canonical_bytes(plan)
        dating_data = backfill.canonical_bytes(dating)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        out = Path(options["out"])
        plan_path = out / f"badges-backfill-{stamp}.json"
        _write_private(plan_path, data)
        _write_private(out / f"badges-backfill-{stamp}-evidence.csv", backfill.evidence_csv(plan).encode("utf-8"))
        dating_path = out / f"dating-{stamp}.json"
        _write_private(dating_path, dating_data)
        return dict(summary, sha256=backfill.sha256_hex(data), plan=str(plan_path), dating=str(dating_path),
                    dating_rows=len(dating["rows"]), dating_sha256=backfill.sha256_hex(dating_data))
