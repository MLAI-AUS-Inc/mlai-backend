"""Backfill, inventory, dating and batch revoke commands (02 §5, PR B9)."""

import json
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from community_chat.tests.badge_rule_support import BASE, SETTINGS, badge_rows, make_user
from community_chat.tests.test_badge_rule_approval_history import recognition
from community_chat.tests.test_badge_rule_community_intro_approved import intro
from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import backfill, daily, keys
from community_chat.volunteer.badges.rules import REGISTRY
from community_chat.volunteer.badges.rules.base import Hit, Rule, reason_for
from community_chat.volunteer.badges.state import start_of_local_day
from community_chat.volunteer.models import BadgeDigestRun, BadgeRuleState, VolunteerSourceReceipt
from roo.models import Ledger

UNTIL = datetime(2026, 11, 1, tzinfo=dt_timezone.utc)
INTRO = REGISTRY["community.intro_approved"]
HISTORY = REGISTRY["approval_history"]
ROO = dict(COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au", COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TWORK",
           COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO")
WRITES = ("INSERT ", "UPDATE ", "DELETE ")


def writes(queries):
    return [query["sql"] for query in queries if query["sql"].lstrip().upper().startswith(WRITES)]


def import_grant(user, badge_id, *, sha="a" * 64, **metadata):
    return VolunteerSourceReceipt.objects.create(
        community=community_id(), source_key=keys.grant_key(user.pk, badge_id), origin=keys.ORIGIN,
        kind=keys.GRANT_KIND, actor=user, status=keys.AWARDED, occurred_at=timezone.now(),
        metadata=dict(badge_id=badge_id, public_reason="Reviewed by the committee.", evidence_ref="review:1",
                      evidence_sha256=sha, reviewer_id=1, **metadata),
    )


def shadowed(*rules, days=20):
    for rule in rules:
        BadgeRuleState.objects.create(
            community=community_id(), rule_id=rule.id, rule_version=rule.version,
            initialised_at=timezone.now() - timedelta(days=days), cursor_at=BASE,
        )

    today = timezone.localdate(timezone=backfill.MELBOURNE)
    versions = {rule.id: rule.version for rule in rules}
    for offset in range(1, days + 1):
        BadgeDigestRun.objects.create(community=community_id(), local_date=today - timedelta(days=offset),
                                     mode="shadow", complete=True, payload={"shadow_completed": versions})


class Twice(Rule):
    """Emits the same hit on two pages, as a tiered rule can (4.1)."""

    id = "founder.startup_added"
    badge_ids = ("startup.add",)

    def __init__(self, user_id):
        self.user_id = user_id

    def source_model(self):
        from founder_tools.models import VibeRaisingCompany

        return VibeRaisingCompany

    def scan(self, *, after, until, limit):
        hit = Hit(self.user_id, "startup.add", None, BASE, "founder_tools.viberaisingcompany:1",
                  reason_for("startup.add"))
        if after is None:
            return [hit], (BASE, 1), True
        return [hit], (BASE, 2), False


@override_settings(**SETTINGS)
class BackfillTestCase(TestCase):
    def setUp(self):
        self.reviewer = make_user("reviewer", is_superuser=True)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)

    def dry(self, rules, until=UNTIL, since=None):
        with backfill.read_only():
            return backfill.build_plan(rules, until=until, since=since)

    def bytes_for(self, rules, until=UNTIL):
        plan, _, _ = self.dry(rules, until)
        data = backfill.canonical_bytes(plan)
        return data, backfill.sha256_hex(data)

    def command(self, *args):
        out = StringIO()
        call_command("backfill_volunteer_badges", *args, stdout=out)
        return json.loads(out.getvalue())


class DryRunTests(BackfillTestCase):
    def test_dry_run_writes_nothing_and_takes_no_lock(self):
        intro(make_user(), BASE)
        recognition(make_user(), BASE)
        shadowed(INTRO)
        with CaptureQueriesContext(connection) as queries:
            result = self.command("--rules", "community.intro_approved,approval_history",
                                  "--until", UNTIL.isoformat(), "--out", str(self.out))
        self.assertEqual(writes(queries.captured_queries), [])
        self.assertFalse(any("FOR UPDATE" in query["sql"] for query in queries.captured_queries))
        if connection.vendor == "postgresql":
            self.assertTrue(any("READ ONLY" in query["sql"] for query in queries.captured_queries))
        self.assertEqual((result["rows"], result["new_holders"]), (2, 2))
        self.assertEqual(result["by_badge"], {"content.recap": 1, "hello.intro": 1})
        self.assertFalse(VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN).exists())
        plan = Path(result["plan"])
        self.assertEqual(backfill.sha256_hex(plan.read_bytes()), result["sha256"])
        self.assertTrue(plan.with_name(plan.stem + "-evidence.csv").exists())
        self.assertEqual(plan.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("@", json.dumps(result))

    def test_until_must_be_a_fixed_past_time(self):
        future = (timezone.now() + timedelta(minutes=5)).isoformat()
        with self.assertRaisesMessage(CommandError, "--until must not be later than now"):
            self.command("--rules", "approval_history", "--until", future, "--out", str(self.out))
        with self.assertRaisesMessage(CommandError, "time zone"):
            self.command("--rules", "approval_history", "--until", "2026-11-01T00:00:00", "--out", str(self.out))

    def test_short_shadow_is_refused_unless_named(self):
        intro(make_user(), BASE)
        shadowed(INTRO, days=3)
        args = ("--rules", "community.intro_approved", "--until", UNTIL.isoformat(), "--out", str(self.out))
        with self.assertRaisesMessage(CommandError, "community.intro_approved"):
            self.command(*args)
        self.assertEqual(self.command(*args, "--allow-short-shadow", "community.intro_approved")["rows"], 1)
        # approval_history never runs in shadow, so it is exempt; a rule that never ran is refused.
        BadgeRuleState.objects.all().delete()
        self.assertEqual(self.command("--rules", "approval_history", "--until", UNTIL.isoformat(),
                                      "--out", str(self.out))["rows"], 0)
        with self.assertRaisesMessage(CommandError, "community.intro_approved"):
            self.command(*args)

    def test_fourteen_observed_dates_and_current_version_required(self):
        now = timezone.now()
        today = timezone.localdate(now, timezone=backfill.MELBOURNE)
        shadowed(INTRO, days=15)
        days = BadgeDigestRun.objects.filter(community=community_id()).order_by("local_date")
        days.filter(local_date=today-timedelta(days=5)).delete()
        self.assertEqual(backfill.short_shadow([INTRO], now=now), [])
        # A pre-version report without a completion marker cannot fill the gap.
        days.filter(local_date=today-timedelta(days=4)).update(payload={"shadow_rules": [INTRO.id]})
        self.assertEqual(backfill.short_shadow([INTRO], now=now), [INTRO.id])
        with mock.patch.object(INTRO, "version", INTRO.version + 1):
            self.assertEqual(backfill.short_shadow([INTRO], now=now), [INTRO.id])
        BadgeDigestRun.objects.create(community=community_id(), local_date=today + timedelta(days=1),
                                     mode="shadow", complete=True, payload={"shadow_completed": {INTRO.id: INTRO.version}})
        self.assertEqual(backfill.short_shadow([INTRO], now=now), [INTRO.id])
        # The fifteenth elapsed day without any successful scan also gives no credit.
        days.update(payload={})
        self.assertEqual(backfill.short_shadow([INTRO], now=now), [INTRO.id])

    def test_status_command_is_read_only_and_aggregate(self):
        shadowed(INTRO, days=5)
        out = StringIO()
        with CaptureQueriesContext(connection) as queries:
            call_command("badge_shadow_status", "--rules", f"{INTRO.id},{HISTORY.id}", stdout=out)
        self.assertEqual(writes(queries.captured_queries), [])
        result = {row["rule_id"]: row for row in json.loads(out.getvalue())["rules"]}
        self.assertEqual(result[INTRO.id], dict(rule_id=INTRO.id, version=INTRO.version, observed=5,
                                               required=14, shortfall=9, backfill_only=False, source_status="backend"))
        self.assertEqual(result[HISTORY.id], dict(rule_id=HISTORY.id, version=HISTORY.version, observed=0,
                                                 required=0, shortfall=0, backfill_only=True, source_status="backfill_only"))
        with self.assertRaisesMessage(CommandError, "unknown_rules"):
            call_command("badge_shadow_status", "--rules", "chat.missing", stdout=StringIO())

    def test_first_cli_apply_rechecks_observed_days_and_replays_the_exact_reviewed_sha(self):
        member = make_user()
        intro(member, BASE)
        data, sha = self.bytes_for([INTRO])
        path = self.out / "unobserved.json"
        path.write_bytes(data)
        args = ("--apply", "--plan", str(path), "--sha256", sha, "--reviewer-id", str(self.reviewer.pk))
        with self.assertRaisesMessage(CommandError, INTRO.id):
            self.command(*args)
        self.assertFalse(badge_rows("hello.intro").exists())
        self.assertEqual(self.command(*args, "--allow-short-shadow", INTRO.id)["created"], 1)
        # This exact reviewed SHA has already written the badge.
        self.assertEqual(self.command(*args)["created"], 0)

    def test_all_includes_approval_history(self):
        self.assertIn(HISTORY, backfill.resolve_rules("all"))
        with self.assertRaises(backfill.PlanError):
            backfill.resolve_rules("community.nope")

    def test_same_data_gives_identical_bytes(self):
        for index in range(3):
            intro(make_user(), BASE + timedelta(minutes=index))
        first, sha = self.bytes_for([INTRO, HISTORY])
        second, again = self.bytes_for([HISTORY, INTRO])
        self.assertEqual((first, sha), (second, again))
        plan = json.loads(first)
        self.assertEqual(sorted(plan), ["community", "excluded", "proposals", "rows", "rule_versions", "since", "until"])
        self.assertEqual([row["member_id"] for row in plan["rows"]], sorted(row["member_id"] for row in plan["rows"]))

    def test_duplicate_hits_across_pages_are_deduped(self):
        member = make_user()
        plan, _, summary = self.dry([Twice(member.pk)])
        self.assertEqual(len(plan["rows"]), 1)
        self.assertEqual(summary["rows"], 1)

    def test_held_and_ineligible_members_are_left_out_as_counts(self):
        held, staff, inactive, fresh = make_user(), make_user(is_staff=True), make_user(), make_user()
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        for member in (held, staff, inactive, fresh):
            intro(member, BASE)
        import_grant(held, "hello.intro")
        plan, _, summary = self.dry([INTRO])
        self.assertEqual([row["member_id"] for row in plan["rows"]], [fresh.pk])
        self.assertEqual(summary["excluded"], {"held": 1, "inactive": 1, "staff": 1})

    def test_fix_bug_without_the_tick_goes_to_proposals(self):
        member = make_user()
        pk = recognition(member, BASE, action="fix_bug")
        plan, _, summary = self.dry([HISTORY])
        self.assertEqual(plan["rows"], [])
        self.assertEqual([(row["member_id"], row["badge_id"], row["recognition_id"]) for row in plan["proposals"]],
                         [(member.pk, "build.bug", str(pk))])
        self.assertEqual(summary["proposals_by_badge"], {"build.bug": 1})

    def test_undated_grants_get_a_dating_row(self):
        member = make_user()
        import_grant(member, "content.recap")
        recognition(member, BASE + timedelta(days=3))
        recognition(member, BASE + timedelta(days=9))
        _, dating, _ = self.dry([HISTORY])
        self.assertEqual(dating["rows"], [dict(source_key=keys.grant_key(member.pk, "content.recap"),
                                               awarded_on="2026-10-04", awarded_on_source="source",
                                               evidence_ref=dating["rows"][0]["evidence_ref"])])


class ApplyTests(BackfillTestCase):
    def test_apply_grants_with_backfill_metadata_and_sets_live_from(self):
        member = make_user()
        pk = recognition(member, BASE)
        intro(member, BASE)
        data, sha = self.bytes_for([INTRO, HISTORY])
        result = backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        self.assertEqual((result["created"], result["exists"], result["live_from_set"]),
                         (2, 0, ["community.intro_approved"]))
        recap = badge_rows("content.recap").get()
        self.assertEqual(recap.recognition_id, pk)
        self.assertEqual((recap.metadata["source"], recap.metadata["evidence_sha256"], recap.metadata["reviewer_id"],
                          recap.metadata["rule_id"], recap.metadata["awarded_on"]),
                         ("backfill", sha, self.reviewer.pk, "approval_history", "2026-10-01"))
        state = BadgeRuleState.objects.get(community=community_id(), rule_id=INTRO.id)
        self.assertEqual(state.live_from, UNTIL)
        self.assertFalse(BadgeRuleState.objects.filter(rule_id="approval_history").exists())

    def test_apply_rechecks_approval_owner_decision_action_date_and_fix_tick(self):
        from community_chat.volunteer.models import VolunteerRecognition

        updates = [
            {"review_history": []}, {"user_id": make_user().pk}, {"action_key": "test_product"},
            {"occurred_at": BASE + timedelta(days=1)},
            {"review_history": [{"decision": "approve", "automatic": False}]},
        ]
        records = [recognition(make_user(), BASE, action="fix_bug", history=[
            {"decision": "approve", "automatic": False, "website_fix_merged": True},
        ]) for _ in updates]
        data, sha = self.bytes_for([HISTORY])
        for pk, changes in zip(records, updates):
            VolunteerRecognition.objects.filter(pk=pk).update(**changes)
        result = backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        self.assertEqual((result["created"], result["evidence_changed"]), (0, len(updates)))

    def test_apply_writes_proposals_never_grants_for_fix_bug(self):
        member = make_user()
        recognition(member, BASE, action="fix_bug")
        data, sha = self.bytes_for([HISTORY])
        result = backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        self.assertEqual((result["created"], result["proposed"]), (0, 1))
        proposal = VolunteerSourceReceipt.objects.get(kind=keys.PROPOSAL_KIND)
        self.assertEqual((proposal.status, proposal.metadata["evidence_sha256"]), (keys.PROPOSED, sha))
        self.assertFalse(badge_rows("build.bug").filter(kind=keys.GRANT_KIND).exists())

    def test_an_approved_fix_bug_proposal_is_linked_and_revoked_on_reversal(self):
        from community_chat.volunteer.badges.approval_links import unlink_grant
        from community_chat.volunteer.badges.proposals import decide_proposal
        from community_chat.volunteer.models import VolunteerRecognition
        from roo.models import PointsAdmin

        member = make_user()
        pk = recognition(member, BASE, action="fix_bug")
        data, sha = self.bytes_for([HISTORY])
        backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        proposal = VolunteerSourceReceipt.objects.get(kind=keys.PROPOSAL_KIND)
        self.assertEqual(proposal.metadata["recognition_id"], str(pk))
        approver = make_user("approver")
        PointsAdmin.objects.create(user=approver, slack_user_id="UAPPROVER", role="committee")
        self.assertEqual(decide_proposal(proposal.pk, approver, "approve").outcome, "approved")
        grant = badge_rows("build.bug").get(kind=keys.GRANT_KIND)
        self.assertEqual((grant.status, grant.recognition_id, grant.metadata["recognition_id"]),
                         (keys.AWARDED, pk, str(pk)))
        record = VolunteerRecognition.objects.get(pk=pk)
        record.status = "reversed"
        record.save(update_fields=["status"])
        self.assertTrue(unlink_grant(member, record))
        grant.refresh_from_db()
        self.assertEqual((grant.status, grant.metadata["revoked_reason"]), (keys.REVOKED, "recognition_reversed"))

    def test_a_fix_bug_proposal_whose_recognition_was_reversed_is_not_approved(self):
        from community_chat.volunteer.badges.proposals import decide_proposal
        from community_chat.volunteer.models import VolunteerRecognition
        from roo.models import PointsAdmin

        member = make_user()
        pk = recognition(member, BASE, action="fix_bug")
        data, sha = self.bytes_for([HISTORY])
        backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        proposal = VolunteerSourceReceipt.objects.get(kind=keys.PROPOSAL_KIND)
        VolunteerRecognition.objects.filter(pk=pk).update(status="reversed")
        approver = make_user("approver")
        PointsAdmin.objects.create(user=approver, slack_user_id="UAPPROVER", role="committee")
        self.assertEqual(decide_proposal(proposal.pk, approver, "approve").outcome, "recognition_reversed")
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, keys.PROPOSED)
        self.assertFalse(badge_rows("build.bug").filter(kind=keys.GRANT_KIND).exists())

    def test_apply_refuses_a_wrong_sha_community_or_rule_version(self):
        intro(make_user(), BASE)
        data, sha = self.bytes_for([INTRO])
        with self.assertRaisesMessage(backfill.PlanError, "sha256_mismatch"):
            backfill.apply_plan(data, sha256="0" * 64, reviewer_id=self.reviewer.pk)
        with mock.patch.object(type(INTRO), "version", 2):
            with self.assertRaisesMessage(backfill.PlanError, "rule_version_changed"):
                backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        with self.settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="elsewhere"):
            with self.assertRaisesMessage(backfill.PlanError, "community_mismatch"):
                backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        plain = make_user()
        with self.assertRaisesMessage(backfill.PlanError, "reviewer_not_allowed"):
            backfill.apply_plan(data, sha256=sha, reviewer_id=plain.pk)
        self.assertFalse(VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN).exists())
        with self.assertRaisesMessage(CommandError, "sha256_mismatch"):
            path = self.out / "plan.json"
            path.write_bytes(data)
            self.command("--apply", "--plan", str(path), "--sha256", "f" * 64, "--reviewer-id", str(self.reviewer.pk))

    def test_a_member_deactivated_since_the_dry_run_is_counted(self):
        member, other = make_user(), make_user()
        intro(member, BASE)
        intro(other, BASE)
        data, sha = self.bytes_for([INTRO])
        member.is_active = False
        member.save(update_fields=["is_active"])
        result = backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        self.assertEqual((result["created"], result["ineligible_now"]), (1, 1))

    def test_a_recognition_reversed_since_the_dry_run_is_not_granted(self):
        from community_chat.volunteer.models import VolunteerRecognition

        pk = recognition(make_user(), BASE)
        data, sha = self.bytes_for([HISTORY])
        VolunteerRecognition.objects.filter(pk=pk).update(status="reversed")
        result = backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        self.assertEqual((result["created"], result["recognition_reversed"]), (0, 1))

    def test_batches_resume_after_a_crash(self):
        members = [make_user() for _ in range(3)]
        for index, member in enumerate(members):
            intro(member, BASE + timedelta(minutes=index))
        data, sha = self.bytes_for([INTRO])
        real, calls = backfill._write_row, []

        def crash_on_third(row, **kwargs):
            calls.append(row["member_id"])
            if len(calls) == 3:
                raise RuntimeError("synthetic crash")
            return real(row, **kwargs)

        with mock.patch.object(backfill, "_write_row", side_effect=crash_on_third):
            with self.assertRaises(RuntimeError):
                backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk, batch_size=1)
        self.assertEqual(badge_rows("hello.intro").count(), 2)
        result = backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk, batch_size=1)
        self.assertEqual((result["created"], result["exists"]), (1, 2))

    def test_rows_after_the_cut_off_are_granted_by_the_first_live_run(self):
        early, late = make_user(), make_user()
        intro(early, BASE)
        data, sha = self.bytes_for([INTRO])
        # Created after the dry run's --until, before switch-on.
        intro(late, UNTIL + timedelta(hours=3))
        backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        now = UNTIL + timedelta(days=2)
        tally = daily._Tally()
        daily.run_rule(INTRO, now=now, until=start_of_local_day(now), auto_grant=True, tally=tally)
        self.assertEqual(tally.counts["created"], 1)
        self.assertEqual(sorted(badge_rows("hello.intro").values_list("actor_id", flat=True)),
                         sorted([early.pk, late.pk]))
        self.assertEqual(badge_rows("hello.intro").get(actor_id=late.pk).metadata["source"], "auto")

    @override_settings(COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True, COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=False)
    def test_reviewed_commands_then_scheduled_cutover_and_member_notice(self):
        from community_chat.volunteer.badges.member import unseen

        cache.delete(daily.LOCK_KEY)
        early, late = make_user(), make_user()
        intro(early, BASE)
        shadowed(*daily.ordered_rules())
        morning = UNTIL + timedelta(days=2, hours=20)
        with mock.patch.object(daily, "delivery_enabled", return_value=False):
            self.assertEqual(daily.run_badge_daily(now=morning)["mode"], "shadow")
            self.assertFalse(badge_rows("hello.intro").exists())
            plan = self.command("--rules", "all", "--until", UNTIL.isoformat(), "--out", str(self.out))
            reviewed = backfill.load_plan(Path(plan["plan"]).read_bytes(), sha256=plan["sha256"])
            self.assertCountEqual(reviewed["rule_versions"], REGISTRY)
            intro(late, UNTIL + timedelta(hours=1))
            args = ("--apply", "--plan", plan["plan"], "--sha256", plan["sha256"],
                    "--reviewer-id", str(self.reviewer.pk))
            applied = self.command(*args)
            self.assertEqual(applied["base_awards"], {"created": 1})
            self.assertCountEqual(applied["live_from_set"], [rule.id for rule in daily.ordered_rules()])
            self.assertEqual(self.command(*args)["base_awards"], {})
            with self.settings(COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True):
                result = daily.run_badge_daily(now=morning + timedelta(days=1))
                self.assertEqual(result["counts"]["created"], 1)
                self.assertEqual(daily.run_badge_daily(now=morning + timedelta(days=1))["status"], "already_ran")
        self.assertEqual(unseen(early)["catch_up"], {"count": 1})
        self.assertEqual(unseen(late)["badges"][0]["id"], "hello.intro")
        self.assertFalse(Ledger.objects.filter(user__in=[early, late]).exists())

    def test_a_rule_without_live_from_writes_nothing_with_auto_grant_on(self):
        intro(make_user(), BASE)
        now = UNTIL + timedelta(days=2)
        tally = daily._Tally()
        daily.run_rule(INTRO, now=now, until=start_of_local_day(now), auto_grant=True, tally=tally)
        self.assertFalse(badge_rows("hello.intro").exists())


class BatchRevokeTests(BackfillTestCase):
    def run_revoke(self, sha, *extra):
        out = StringIO()
        call_command("revoke_volunteer_badge", "--batch-sha256", sha, "--reason-code", "withdrawn",
                     "--actor-id", str(self.reviewer.pk), *extra, stdout=out)
        return json.loads(out.getvalue())

    def test_batch_revoke_touches_only_that_batch(self):
        member, other, fixer = make_user(), make_user(), make_user()
        recognition(member, BASE)
        recognition(fixer, BASE, action="fix_bug")
        data, sha = self.bytes_for([HISTORY])
        backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        import_grant(other, "content.recap", sha=sha)        # reviewed import row with the same digest
        recognition(other, BASE, action="event_recap")
        import_grant(member, "hello.intro")
        preview = self.run_revoke(sha)
        self.assertEqual((preview["grants"], preview["proposals"], preview["applied"]), (1, 1, False))
        self.assertEqual(badge_rows("content.recap").filter(actor_id=member.pk).get().status, keys.AWARDED)
        applied = self.run_revoke(sha, "--apply")
        self.assertEqual((applied["revoked"], applied["skipped"]), (1, 1))
        grant = badge_rows("content.recap").get(actor_id=member.pk)
        self.assertEqual((grant.status, grant.metadata["revoked_reason"]), (keys.REVOKED, "backfill_batch_withdrawn"))
        self.assertNotIn("manual_revoke", grant.metadata)
        self.assertEqual(grant.metadata["history"][-1]["evidence_sha256"], sha)
        self.assertEqual(badge_rows("content.recap").get(actor_id=other.pk).status, keys.AWARDED)
        self.assertEqual(badge_rows("hello.intro").get(actor_id=member.pk).status, keys.AWARDED)
        self.assertEqual(VolunteerSourceReceipt.objects.get(kind=keys.PROPOSAL_KIND).status, keys.SKIPPED)

    def test_batch_mode_refuses_mixed_or_short_arguments(self):
        with self.assertRaisesMessage(CommandError, "64-character"):
            self.run_revoke("abc")
        with self.assertRaisesMessage(CommandError, "cannot be combined"):
            self.run_revoke("a" * 64, "--member-id", "1")


class InventoryTests(BackfillTestCase):
    def test_inventory_counts_and_makes_no_writes(self):
        member, staff = make_user(), make_user(is_staff=True)
        import_grant(member, "event.crew", sha="b" * 64)
        import_grant(staff, "event.crew", sha="b" * 64, awarded_on="2026-01-02")
        intro(member, BASE)
        data, sha = self.bytes_for([INTRO])
        backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        out = StringIO()
        with CaptureQueriesContext(connection) as queries:
            call_command("badge_receipt_inventory", stdout=out)
        self.assertEqual(writes(queries.captured_queries), [])
        result = json.loads(out.getvalue())
        self.assertEqual(result["total_holdings"], 3)
        self.assertEqual(result["holders_by_badge"], {"event.crew": 2, "hello.intro": 1})
        self.assertEqual(result["grants_by_source"], {"backfill": {"awarded": 1}, "import": {"awarded": 2}})
        self.assertEqual((result["grants_with_awarded_on"], result["grants_without_awarded_on"]), (2, 1))
        self.assertEqual(result["batch_count"], 2)
        self.assertEqual({row["batch"] for row in result["batches"]}, {"b" * 12, sha[:12]})
        self.assertEqual(result["staff_badge_holders"], 1)
        self.assertEqual(result["ineligible_by_reason"], {"staff": 1})
        text = out.getvalue()
        self.assertNotIn("@", text)
        self.assertNotIn(sha, text)


class DatingTests(BackfillTestCase):
    def test_dating_sets_only_the_dating_keys(self):
        member = make_user()
        grant = import_grant(member, "content.recap")
        before = dict(grant.metadata)
        recognition(member, BASE)
        _, dating, _ = self.dry([HISTORY])
        data = backfill.canonical_bytes(dating)
        path = self.out / "dating.json"
        path.write_bytes(data)
        out = StringIO()
        call_command("date_volunteer_badges", "--plan", str(path), stdout=out)
        self.assertEqual(json.loads(out.getvalue())["would_date"], 1)
        grant.refresh_from_db()
        self.assertNotIn("awarded_on", grant.metadata)
        sha = backfill.sha256_hex(data)
        result = backfill.apply_dating(data, sha256=sha, reviewer_id=self.reviewer.pk)
        self.assertEqual(result["dated"], 1)
        grant.refresh_from_db()
        changed = {key: value for key, value in grant.metadata.items() if before.get(key) != value}
        self.assertEqual(changed, dict(awarded_on="2026-10-01", awarded_on_source="source",
                                       dated_by=self.reviewer.pk, dated_with_sha256=sha))
        self.assertEqual(backfill.apply_dating(data, sha256=sha, reviewer_id=self.reviewer.pk),
                         {"already_dated": 1, "dated": 0})

    def test_dating_does_not_use_an_approval_reassigned_after_review(self):
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        grant = import_grant(member, "content.recap")
        pk = recognition(member, BASE)
        _, dating, _ = self.dry([HISTORY])
        VolunteerRecognition.objects.filter(pk=pk).update(user=make_user())
        data = backfill.canonical_bytes(dating)
        self.assertEqual(backfill.preview_dating(dating), {"evidence_changed": 1})
        result = backfill.apply_dating(data, sha256=backfill.sha256_hex(data), reviewer_id=self.reviewer.pk)
        self.assertEqual(result, {"evidence_changed": 1, "dated": 0})
        grant.refresh_from_db()
        self.assertNotIn("awarded_on", grant.metadata)

    def test_a_date_after_the_grant_day_is_refused(self):
        member = make_user()
        grant = import_grant(member, "content.recap")
        VolunteerSourceReceipt.objects.filter(pk=grant.pk).update(occurred_at=BASE - timedelta(days=5))
        recognition(member, BASE)
        _, dating, _ = self.dry([HISTORY])
        data = backfill.canonical_bytes(dating)
        result = backfill.apply_dating(data, sha256=backfill.sha256_hex(data), reviewer_id=self.reviewer.pk)
        self.assertEqual(result, {"after_grant": 1, "dated": 0})


class FakeSlack:
    def __init__(self):
        self.posts = []

    def auth_test(self):
        return {"ok": True, "team_id": "TWORK", "user_id": "UROO"}

    def conversations_open(self, users):
        return {"ok": True, "channel": {"id": "D0OWNER"}}

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": "1700000000.000001"}


@override_settings(**ROO)
class NotifyOwnerTests(BackfillTestCase):
    def test_owner_gets_one_review_dm_with_counts_and_the_sha(self):
        from roo.models import StaffDigestDelivery

        owner = make_user("owner", slack_id="UOWNER", is_superuser=True)
        intro(make_user(), BASE)
        recognition(make_user(), BASE, action="fix_bug")
        data, sha = self.bytes_for([INTRO, HISTORY])
        fake = FakeSlack()
        with self.settings(BADGE_DIGEST_OWNER_ACCOUNT_IDS={str(owner.pk)}):
            first = backfill.notify_owner(data, client_factory=lambda: fake)
            again = backfill.notify_owner(data, client_factory=lambda: fake)
        self.assertEqual((first["sent"], again.get("already_sent")), (1, 1))
        self.assertEqual(len(fake.posts), 1)
        text = fake.posts[0]["text"]
        self.assertIn(sha, text)
        self.assertIn("hello.intro 1", text)
        self.assertIn("Proposals for a second person: 1", text)
        self.assertNotIn("@", text)
        row = StaffDigestDelivery.objects.get()
        self.assertEqual((row.notification, row.state, row.recipient_id), ("badge_backfill_review", "sent", owner.pk))
        self.assertFalse(VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN).exists())

    def test_no_owner_configured(self):
        intro(make_user(), BASE)
        data, _ = self.bytes_for([INTRO])
        self.assertEqual(backfill.notify_owner(data, client_factory=FakeSlack)["status"], "no_reachable_owner")


class SchedulerBoundaryTests(TestCase):
    def test_the_scheduler_never_mentions_the_backfill(self):
        import core.management.commands.run_scheduled_discovery as scheduler

        source = Path(scheduler.__file__).read_text(encoding="utf-8")
        for name in ("backfill", "badge_receipt_inventory", "date_volunteer_badges", "revoke_volunteer_badge"):
            self.assertNotIn(name, source)


@override_settings(**SETTINGS)
class WaveTwoTierTests(BackfillTestCase):
    """B10: tiered rules in the backfill. Each tier is its own plan row, dated by its crossing."""

    RULE = REGISTRY["mentoring.mentee_sessions_held"]

    def sessions(self, member, count):
        from community_chat.tests.badge_rule_factories import held, mentor

        for day in range(count):
            held(mentor(), member, BASE + timedelta(days=day))

    def test_tier_rows_are_planned_once_across_small_pages(self):
        member = make_user()
        self.sessions(member, 6)
        with mock.patch.object(type(self.RULE), "row_cap", 2):
            plan, _, summary = self.dry([self.RULE])
        self.assertEqual([(row["badge_id"], row["tier"], row["awarded_on"]) for row in plan["rows"]],
                         [("mentee.done", 1, "2026-10-01"), ("mentee.done", 5, "2026-10-05")])
        self.assertEqual(summary["rows"], 2)

    def test_apply_writes_the_base_grant_and_each_tier(self):
        member = make_user()
        self.sessions(member, 5)
        data, sha = self.bytes_for([self.RULE])
        applied = backfill.apply_plan(data, sha256=sha, reviewer_id=self.reviewer.pk)
        self.assertEqual(applied["base_awards"], {"created": 1})
        self.assertEqual(applied["tier_awards"], {"created": 2})
        rows = badge_rows("mentee.done").filter(actor_id=member.pk)
        self.assertEqual(sorted((row.kind, row.metadata.get("threshold")) for row in rows),
                         [("badge_grant", None), ("badge_tier", 1), ("badge_tier", 5)])
        self.assertEqual({row.metadata["source"] for row in rows}, {"backfill"})
        again, sha_again = self.bytes_for([self.RULE])
        self.assertEqual(backfill.load_plan(again, sha256=sha_again)["rows"], [])
