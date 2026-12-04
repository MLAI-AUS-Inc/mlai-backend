"""Badge grant, tier, revoke and proposal services; requires approved disposable migrations."""

import hashlib
import io
import json
import tempfile
import uuid
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from community_chat.models import AccountDeletionRequest
from community_chat.volunteer.access import VolunteerError
from community_chat.volunteer.badges import catalogue, keys
from community_chat.volunteer.badges.catalogue import normalise
from community_chat.volunteer.badges.eligibility import eligible, ineligible_ids
from community_chat.volunteer.badges.grants import (
    BadgeGrantError, grant_badge, grant_tier, reactivate, revoke_badge, revoke_tier,
)
from community_chat.volunteer.badges.proposals import decide_proposal, propose_badge, proposal_version
from community_chat.volunteer.models import VolunteerSourceReceipt
from core.models import AccountBan
from roo.models import PointsAdmin

SCOPE = "badge-engine-tests"
AUTO = "test.auto"
TIERED = "test.tiered"
REVIEWED = "event.lead"


def test_catalogue():
    rows = dict(catalogue.badge_catalogue.__wrapped__())
    rows[AUTO] = normalise(dict(id=AUTO, name="Auto test", track="Events", criterion="Did a thing",
                                mode="auto", rule="events.test_rule", reversible=True))
    rows[TIERED] = normalise(dict(id=TIERED, name="Tier test", track="Events", criterion="Did things",
                                  mode="auto", rule="events.test_rule", tiers=[1, 5, 10],
                                  unit=["event", "events"]))
    return rows


RULES = {"events.test_rule": SimpleNamespace(id="events.test_rule", version=1, badge_ids=(AUTO, TIERED))}


@override_settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=SCOPE, APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=())
class BadgeServiceTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        rows = test_catalogue()
        cls._patches = [
            mock.patch.object(catalogue, "badge_catalogue", return_value=rows),
            mock.patch.object(catalogue, "registry", return_value=RULES),
        ]
        for patcher in cls._patches:
            patcher.start()

    @classmethod
    def tearDownClass(cls):
        for patcher in cls._patches:
            patcher.stop()
        super().tearDownClass()

    def setUp(self):
        self.users = get_user_model().objects
        self.member = self.users.create_user(email="badge-member@example.test")
        self.today = timezone.localdate(timezone=timezone.get_default_timezone()) - timedelta(days=1)

    def grant(self, user=None, badge_id=AUTO, **kwargs):
        options = dict(source="auto", awarded_on=self.today, evidence_ref="test.row:1",
                       public_reason="Turned up and did the thing.", rule_id="events.test_rule", rule_version=1)
        options.update(kwargs)
        with transaction.atomic():
            return grant_badge(user or self.member, badge_id, **options)

    def tier(self, threshold, user=None, **kwargs):
        options = dict(source="auto", awarded_on=self.today, evidence_ref="test.row:1",
                       public_reason="Turned up to several things.", rule_id="events.test_rule", rule_version=1)
        options.update(kwargs)
        with transaction.atomic():
            return grant_tier(user or self.member, TIERED, threshold, **options)

    def row(self, key):
        return VolunteerSourceReceipt.objects.get(community=SCOPE, source_key=key)


class GrantBadgeTests(BadgeServiceTestCase):
    def test_grant_writes_one_row_with_engine_metadata(self):
        result = self.grant()
        self.assertEqual((result.status, result.key), ("created", keys.grant_key(self.member.pk, AUTO)))
        row = self.row(result.key)
        self.assertEqual((row.origin, row.kind, row.status, row.actor_id),
                         (keys.ORIGIN, keys.GRANT_KIND, keys.AWARDED, self.member.pk))
        self.assertEqual(row.metadata, dict(
            badge_id=AUTO, public_reason="Turned up and did the thing.", public_url=None,
            evidence_ref="test.row:1", awarded_on=self.today.isoformat(), awarded_on_source="source",
            source="auto", rule_id="events.test_rule", rule_version=1,
        ))
        again = self.grant(public_reason="A different reason entirely.")
        self.assertEqual(again.status, "exists")
        self.assertEqual(self.row(result.key).metadata["public_reason"], "Turned up and did the thing.")
        self.assertEqual(VolunteerSourceReceipt.objects.filter(community=SCOPE).count(), 1)

    def test_unknown_badge_and_inactive_rule(self):
        self.assertEqual(self.grant(badge_id="nope.nope").status, "unknown_badge")
        with mock.patch.object(catalogue, "registry", return_value={}):
            result = self.grant()
        self.assertEqual((result.status, result.reason), ("unknown_badge", "inactive_rule"))
        self.assertFalse(VolunteerSourceReceipt.objects.filter(community=SCOPE).exists())

    def test_input_validation(self):
        cases = [
            dict(public_reason="too short"), dict(public_reason="x" * 281), dict(evidence_ref="ab"),
            dict(evidence_ref="x" * 101), dict(public_url="https://example.test/private"),
            dict(awarded_on=timezone.now().date() + timedelta(days=3)), dict(awarded_on=timezone.now()),
            dict(source="import"), dict(rule_id=None), dict(rule_version=0), dict(extra={"email": "x"}),
            dict(extra={"awarded_on_source": "guess"}),
        ]
        for case in cases:
            with self.assertRaises(BadgeGrantError, msg=case):
                self.grant(**case)
        self.assertEqual(self.grant(public_url="https://luma.com/abc").status, "created")
        self.assertFalse(VolunteerSourceReceipt.objects.filter(community=SCOPE).exclude(
            metadata__public_url="https://luma.com/abc").exists())

    def test_inactive_member_is_ineligible_and_never_raises(self):
        self.member.is_active = False
        self.member.save(update_fields=["is_active"])
        result = self.grant()
        self.assertEqual((result.status, result.reason), ("ineligible", "inactive"))

    def test_member_deactivated_after_the_check_is_caught_under_the_lock(self):
        get_user_model().objects.filter(pk=self.member.pk).update(is_active=False)
        with mock.patch("community_chat.volunteer.badges.grants.ineligible_ids", return_value={}):
            result = self.grant()
        self.assertEqual((result.status, result.reason), ("ineligible", "inactive"))
        self.assertFalse(VolunteerSourceReceipt.objects.filter(community=SCOPE).exists())

    def test_staff_ok_controls_staff_accounts(self):
        staff = self.users.create_user(email="badge-staff@example.test", is_staff=True)
        self.assertEqual(self.grant(staff).reason, "staff")
        self.assertEqual(eligible(staff, AUTO), (False, "staff"))
        self.assertEqual(eligible(staff, REVIEWED), (True, None))
        result = self.grant(staff, REVIEWED, source="approval", rule_id=None, rule_version=None)
        self.assertEqual(result.status, "created")

    def test_synthetic_placeholder_banned_and_deleting_accounts(self):
        synthetic = self.users.create_user(email="badge-synthetic@example.test")
        placeholder = self.users.create_user(email="U123@slack.placeholder.com")
        banned = self.users.create_user(email="badge-banned@example.test")
        lifted = self.users.create_user(email="badge-lifted@example.test")
        deleting = self.users.create_user(email="badge-deleting@example.test")
        done = self.users.create_user(email="badge-done@example.test")
        AccountBan.objects.create(user=banned, email=banned.email)
        AccountBan.objects.create(user=lifted, email=lifted.email, revoked_at=timezone.now())
        AccountDeletionRequest.objects.create(user=deleting, scope="shared_mlai_account", policy_version="test")
        AccountDeletionRequest.objects.create(user=done, scope="shared_mlai_account", status="completed",
                                              policy_version="test")
        with override_settings(APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=(str(synthetic.community_chat_profile_id),)):
            with self.assertNumQueries(3):
                reasons = ineligible_ids([u.pk for u in (synthetic, placeholder, banned, lifted, deleting, done)]
                                         + [999_999])
            self.assertEqual(self.grant(synthetic).reason, "synthetic")
        self.assertEqual(reasons, {synthetic.pk: "synthetic", placeholder.pk: "placeholder", banned.pk: "banned",
                                   deleting.pk: "deleting", 999_999: "inactive"})
        self.assertEqual(self.grant(placeholder).reason, "placeholder")
        self.assertEqual(self.grant(lifted).status, "created")
        self.assertEqual(self.grant(done).status, "created")

    def test_dry_run_validates_takes_no_lock_and_writes_nothing(self):
        with CaptureQueriesContext(connection) as queries:
            result = self.grant(dry_run=True)
            tier = self.tier(5, dry_run=True)
        self.assertEqual((result.status, tier.status), ("dry_run", "dry_run"))
        self.assertFalse(any("FOR UPDATE" in query["sql"].upper() for query in queries.captured_queries))
        self.assertFalse(any(query["sql"].upper().startswith(("INSERT", "UPDATE"))
                             for query in queries.captured_queries))
        with self.assertRaises(BadgeGrantError):
            self.grant(dry_run=True, public_reason="short")
        self.assertFalse(VolunteerSourceReceipt.objects.filter(community=SCOPE).exists())

    def test_approval_grant_sets_the_recognition_link(self):
        from community_chat.volunteer.models import VolunteerRecognition

        recognition = VolunteerRecognition.objects.create(
            community=SCOPE, user=self.member, action_key="fix_bug", outcome_key="test-outcome", status="approved",
            occurred_at=timezone.now(),
        )
        result = self.grant(badge_id=REVIEWED, source="approval", rule_id=None, rule_version=None,
                            recognition=recognition)
        row = self.row(result.key)
        self.assertEqual(row.recognition_id, recognition.pk)
        self.assertEqual(row.metadata["recognition_id"], str(recognition.pk))
        self.assertFalse(revoke_badge(self.member, REVIEWED, reason_code="reversed",
                                      recognition=SimpleNamespace(pk=uuid.UUID(int=1))))
        self.assertTrue(revoke_badge(self.member, REVIEWED, reason_code="reversed", recognition=recognition))


class ReactivationTests(BadgeServiceTestCase):
    def test_engine_revoke_then_grant_reactivates_with_history(self):
        key = self.grant().key
        self.assertTrue(revoke_badge(self.member, AUTO, reason_code="refunded"))
        row = self.row(key)
        self.assertEqual(row.status, keys.REVOKED)
        self.assertEqual(row.metadata["revoked_reason"], "refunded")
        self.assertFalse(revoke_badge(self.member, AUTO, reason_code="refunded"))
        result = self.grant()
        self.assertEqual(result.status, "reactivated")
        row = self.row(key)
        self.assertEqual(row.status, keys.AWARDED)
        self.assertNotIn("revoked_reason", row.metadata)
        self.assertEqual([entry["action"] for entry in row.metadata["history"]], ["revoked", "reactivated"])
        self.assertEqual(row.metadata["history"][1]["revoked_reason"], "refunded")

    def test_manual_revoke_is_held(self):
        key = self.grant().key
        admin = self.users.create_user(email="badge-admin@example.test", is_superuser=True)
        self.assertTrue(revoke_badge(self.member, AUTO, reason_code="mistake", actor=admin,
                                     only_sources=None, manual=True))
        self.assertTrue(self.row(key).metadata["manual_revoke"])
        result = self.grant()
        self.assertEqual((result.status, result.reason), ("exists", "revoked_hold"))
        self.assertFalse(reactivate(self.member, AUTO))
        self.assertEqual(self.row(key).status, keys.REVOKED)

    def test_reviewed_import_rows_are_never_touched(self):
        key = keys.grant_key(self.member.pk, REVIEWED)
        imported = dict(reviewer_id=1, evidence_sha256="a" * 64, badge_id=REVIEWED,
                        public_reason="Led a public workshop.", public_url=None, evidence_ref="private:1")
        VolunteerSourceReceipt.objects.create(
            community=SCOPE, source_key=key, origin=keys.ORIGIN, kind=keys.GRANT_KIND, actor=self.member,
            status=keys.AWARDED, metadata=imported, occurred_at=timezone.now(),
        )
        result = self.grant(badge_id=REVIEWED, source="approval", rule_id=None, rule_version=None)
        self.assertEqual(result.status, "exists")
        self.assertFalse(revoke_badge(self.member, REVIEWED, reason_code="refunded"))
        self.assertEqual(self.row(key).metadata, imported)
        VolunteerSourceReceipt.objects.filter(source_key=key).update(status=keys.REVOKED)
        result = self.grant(badge_id=REVIEWED, source="approval", rule_id=None, rule_version=None)
        self.assertEqual((result.status, result.reason), ("exists", "revoked_hold"))
        self.assertEqual(self.row(key).metadata, imported)

    def test_key_conflict_with_another_kind_raises(self):
        VolunteerSourceReceipt.objects.create(
            community=SCOPE, source_key=keys.grant_key(self.member.pk, AUTO), origin="other",
            kind=keys.GRANT_KIND, actor=self.member, status=keys.AWARDED, occurred_at=timezone.now(),
        )
        with self.assertRaises(BadgeGrantError):
            self.grant()


class TierTests(BadgeServiceTestCase):
    def test_tier_creates_base_and_tier_rows(self):
        self.assertEqual(self.tier(5).status, "created")
        base = self.row(keys.grant_key(self.member.pk, TIERED))
        tier = self.row(keys.tier_key(self.member.pk, TIERED, 5))
        self.assertEqual(base.kind, keys.GRANT_KIND)
        self.assertEqual((tier.kind, tier.metadata["tier"], tier.metadata["threshold"]), (keys.TIER_KIND, 2, 5))
        self.assertEqual(self.tier(5).status, "exists")
        self.assertEqual(self.tier(10).status, "created")
        with self.assertRaises(BadgeGrantError):
            self.tier(7)

    def test_revoking_the_badge_revokes_its_tiers(self):
        self.tier(1)
        self.tier(5)
        self.assertTrue(revoke_badge(self.member, TIERED, reason_code="count_fell"))
        statuses = set(VolunteerSourceReceipt.objects.filter(community=SCOPE).values_list("status", flat=True))
        self.assertEqual(statuses, {keys.REVOKED})

    def test_revoke_one_tier(self):
        self.tier(5)
        self.assertTrue(revoke_tier(self.member, TIERED, 5, reason_code="count_fell"))
        self.assertEqual(self.row(keys.grant_key(self.member.pk, TIERED)).status, keys.AWARDED)
        self.assertEqual(self.row(keys.tier_key(self.member.pk, TIERED, 5)).status, keys.REVOKED)
        self.assertEqual(self.tier(5).status, "reactivated")

    def test_held_base_holds_the_tier(self):
        self.grant(badge_id=TIERED)
        revoke_badge(self.member, TIERED, reason_code="mistake", only_sources=None, manual=True)
        result = self.tier(5)
        self.assertEqual((result.status, result.reason), ("exists", "revoked_hold"))
        self.assertFalse(VolunteerSourceReceipt.objects.filter(kind=keys.TIER_KIND).exists())

    def test_bad_reason_code(self):
        with self.assertRaises(BadgeGrantError):
            revoke_badge(self.member, AUTO, reason_code="Bad Code")


class ProposalTests(BadgeServiceTestCase):
    def setUp(self):
        super().setUp()
        self.nominator = self.committee("nominator", "U0NOMINATOR")
        self.approver = self.committee("approver", "U0APPROVER")

    def committee(self, name, slack_id, role="committee"):
        user = self.users.create_user(email=f"badge-{name}@example.test")
        PointsAdmin.objects.create(user=user, slack_user_id=slack_id, role=role)
        return user

    def propose(self, **kwargs):
        options = dict(nominator=self.nominator, evidence_ref="nomination:1",
                       public_reason="Led the October build night.", awarded_on=self.today)
        options.update(kwargs)
        return propose_badge(self.member, REVIEWED, **options)

    def proposal(self):
        return VolunteerSourceReceipt.objects.get(community=SCOPE, kind=keys.PROPOSAL_KIND, status=keys.PROPOSED)

    def test_propose_once_while_open(self):
        first = self.propose()
        self.assertEqual((first.status, first.key), ("created", keys.proposal_key(self.member.pk, REVIEWED, 1)))
        row = self.row(first.key)
        self.assertEqual(row.metadata["nominated_by"], self.nominator.pk)
        second = self.propose()
        self.assertEqual((second.status, second.reason, second.key), ("exists", "open", first.key))
        with self.assertRaises(BadgeGrantError):
            propose_badge(self.member, REVIEWED, nominator=self.member, evidence_ref="nomination:1",
                          public_reason="Nominated themself here.", awarded_on=self.today)

    def test_approve_grants_and_is_idempotent(self):
        row = self.row(self.propose().key)
        decision = decide_proposal(row.pk, self.approver, "approve", version_token=proposal_version(row))
        self.assertEqual((decision.outcome, decision.grant.status), ("approved", "created"))
        grant = self.row(keys.grant_key(self.member.pk, REVIEWED))
        self.assertEqual((grant.metadata["source"], grant.metadata["proposal_key"], grant.metadata["approved_by"],
                          grant.metadata["nominated_by"]),
                         ("approval", row.source_key, self.approver.pk, self.nominator.pk))
        row.refresh_from_db()
        self.assertEqual(row.status, keys.AWARDED)
        self.assertEqual(row.metadata["history"][-1]["decision"], "approve")
        self.assertEqual(decide_proposal(row.pk, self.approver, "approve").outcome, "approved")
        self.assertEqual(decide_proposal(row.pk, self.approver, "skip").outcome, "already_decided")
        self.assertEqual(self.propose().reason, "held")

    def test_skip_never_blocks_a_later_proposal_or_grant(self):
        row = self.row(self.propose().key)
        self.assertEqual(decide_proposal(row.pk, self.approver, "skip").outcome, "skipped")
        self.assertFalse(VolunteerSourceReceipt.objects.filter(kind=keys.GRANT_KIND).exists())
        self.assertEqual(self.propose().key, keys.proposal_key(self.member.pk, REVIEWED, 2))

    def test_refusals(self):
        row = self.row(self.propose().key)
        outsider = self.users.create_user(email="badge-outsider@example.test")
        lead = self.committee("lead", "U0LEAD", role="portfolio_lead")
        for approver, code in ((outsider, "not_allowed"), (lead, "not_allowed"),
                               (self.nominator, "self_decision")):
            with self.assertRaises(VolunteerError) as raised:
                decide_proposal(row.pk, approver, "approve")
            self.assertEqual(raised.exception.code, code)
        with self.assertRaises(VolunteerError) as raised:
            decide_proposal(row.pk, self.approver, "maybe")
        self.assertEqual(raised.exception.code, "invalid_decision")
        with self.assertRaises(VolunteerError) as raised:
            decide_proposal(row.pk, self.approver, "approve", version_token="stale")
        self.assertEqual(raised.exception.code, "stale_proposal")
        self.assertEqual(self.proposal().pk, row.pk)

    def test_member_cannot_decide_their_own(self):
        PointsAdmin.objects.create(user=self.member, slack_user_id="U0MEMBER", role="committee")
        row = self.row(self.propose().key)
        with self.assertRaises(VolunteerError) as raised:
            decide_proposal(row.pk, self.member, "approve")
        self.assertEqual(raised.exception.code, "self_decision")

    def test_approving_a_manually_revoked_badge_is_held_back_and_stays_open(self):
        first = self.row(self.propose().key)
        decide_proposal(first.pk, self.approver, "approve")
        self.assertTrue(revoke_badge(self.member, REVIEWED, reason_code="committee_review", manual=True))
        row = self.row(self.propose().key)
        decision = decide_proposal(row.pk, self.approver, "approve")
        self.assertEqual((decision.outcome, decision.grant.reason), ("held_back", "revoked_hold"))
        row.refresh_from_db()
        self.assertEqual(row.status, keys.PROPOSED)
        self.assertNotIn("approved_by", row.metadata)
        self.assertEqual(self.row(keys.grant_key(self.member.pk, REVIEWED)).status, keys.REVOKED)
        self.assertEqual(decide_proposal(row.pk, self.approver, "skip").outcome, "skipped")

    def test_ineligible_member_is_not_proposed(self):
        self.member.is_active = False
        self.member.save(update_fields=["is_active"])
        self.assertEqual(self.propose().reason, "inactive")


@override_settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=SCOPE)
class RevokeCommandTests(BadgeServiceTestCase):
    def run_command(self, **options):
        output = io.StringIO()
        call_command("revoke_volunteer_badge", stdout=output, **options)
        return json.loads(output.getvalue())

    def test_preview_then_apply(self):
        admin = self.users.create_user(email="badge-revoker@example.test", is_superuser=True)
        self.tier(5)
        base = dict(member_id=self.member.pk, badge=TIERED, reason_code="mistake", actor_id=admin.pk)
        self.assertEqual(self.run_command(**base), dict(applied=False, changed=False, grants=1, tiers=1))
        self.assertFalse(VolunteerSourceReceipt.objects.filter(status=keys.REVOKED).exists())
        self.assertEqual(self.run_command(apply=True, **base), dict(applied=True, changed=True, grants=1, tiers=1))
        grant = self.row(keys.grant_key(self.member.pk, TIERED))
        self.assertTrue(grant.metadata["manual_revoke"])
        self.assertEqual(grant.metadata["revoked_by"], admin.pk)
        self.assertEqual(self.run_command(apply=True, **base)["grants"], 0)

    def test_single_tier(self):
        admin = self.users.create_user(email="badge-revoker@example.test", is_superuser=True)
        self.tier(5)
        result = self.run_command(member_id=self.member.pk, badge=TIERED, tier=5, reason_code="mistake",
                                  actor_id=admin.pk, apply=True)
        self.assertEqual(result, dict(applied=True, changed=True, grants=0, tiers=1))
        self.assertEqual(self.row(keys.grant_key(self.member.pk, TIERED)).status, keys.AWARDED)

    def test_refusals(self):
        committee = self.users.create_user(email="badge-committee@example.test")
        PointsAdmin.objects.create(user=committee, slack_user_id="U0COMMITTEE", role="committee")
        admin = self.users.create_user(email="badge-revoker@example.test", is_superuser=True)
        for options in (
            dict(actor_id=committee.pk, badge=AUTO, reason_code="mistake"),
            dict(actor_id=admin.pk, badge="nope.nope", reason_code="mistake"),
            dict(actor_id=admin.pk, badge=TIERED, tier=7, reason_code="mistake"),
            dict(actor_id=admin.pk, badge=AUTO, reason_code="Bad"),
        ):
            with self.assertRaises(CommandError, msg=options):
                self.run_command(member_id=self.member.pk, **options)


@override_settings(
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=SCOPE,
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=True,
)
class ImportCoexistenceTests(BadgeServiceTestCase):
    def setUp(self):
        super().setUp()
        from community_chat.volunteer.models import VolunteerMemberState

        self.reviewer = self.users.create_user(email="badge-reviewer@example.test", is_superuser=True)
        VolunteerMemberState.objects.create(community=SCOPE, user=self.member, historical_ledger_cutoff=0,
                                            historical_microroo=0)
        self.manifest = dict(community=SCOPE, evidence_sha256="c" * 64, members=[self.member.pk], grants=[
            dict(member_id=self.member.pk, badge_id=REVIEWED, reason="Led a public community workshop.",
                 evidence_ref="private-reference"),
        ])

    def publish(self, **options):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review.json"
            path.write_text(json.dumps(self.manifest))
            call_command("import_volunteer_badges", str(path), reviewer_id=self.reviewer.pk, stdout=output,
                         **options)
        return json.loads(output.getvalue())

    def test_engine_grant_is_skipped_not_reviewed(self):
        self.grant(badge_id=REVIEWED, source="approval", rule_id=None, rule_version=None)
        result = self.publish(apply=True)
        self.assertEqual((result["new"], result["existing"], result["skipped_engine"], result["skipped_revoked"]),
                         (0, 0, 1, 0))
        self.assertEqual(self.row(keys.grant_key(self.member.pk, REVIEWED)).metadata["source"], "approval")

    def test_revoked_import_row_is_skipped(self):
        self.publish(apply=True)
        VolunteerSourceReceipt.objects.filter(kind=keys.GRANT_KIND).update(status=keys.REVOKED)
        result = self.publish(apply=True)
        self.assertEqual((result["new"], result["skipped_revoked"]), (0, 1))

    def test_post_publication_keys_do_not_force_a_review(self):
        self.publish(apply=True)
        row = self.row(keys.grant_key(self.member.pk, REVIEWED))
        row.metadata = dict(row.metadata, seen_at="2026-11-01T00:00:00Z", member_visibility="hidden", history=[],
                            awarded_on="2026-10-01", dated_by=1, dated_with_sha256="d" * 64)
        row.save(update_fields=["metadata"])
        result = self.publish(apply=True)
        self.assertEqual((result["new"], result["existing"]), (0, 1))
        self.manifest["grants"][0]["reason"] = "A changed reviewed reason."
        with self.assertRaises(CommandError):
            self.publish(apply=True)

    def test_counts_never_attach_to_engine_grants(self):
        # A backfill grant carries both values the count import compares, so only the source check refuses it.
        self.grant(badge_id=REVIEWED, source="backfill", extra={"evidence_sha256": "b" * 64, "reviewer_id": 1})
        grant = self.row(keys.grant_key(self.member.pk, REVIEWED))
        data = dict(community=SCOPE, review_state="approved", rule_version="test-v1",
                    source_manifest_sha256="a" * 64, rows=[dict(
                        member_id=self.member.pk, badge_id=REVIEWED, grant_id=str(grant.pk),
                        grant_evidence_sha256="b" * 64, grant_evidence_ref=grant.metadata["evidence_ref"],
                        count=2, status="exact", progress={})])
        raw = json.dumps(data).encode()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "counts.json"
            path.write_bytes(raw)
            with self.assertRaises(CommandError):
                call_command("import_volunteer_badge_counts", str(path), sha256=hashlib.sha256(raw).hexdigest(),
                             reviewer_id=self.reviewer.pk, apply=True, stdout=io.StringIO())
        self.assertFalse(VolunteerSourceReceipt.objects.filter(kind="badge_earn_count").exists())


class AwardedOnTests(BadgeServiceTestCase):
    def test_awarded_on_today_in_melbourne_is_allowed(self):
        from zoneinfo import ZoneInfo

        today = timezone.localdate(timezone=ZoneInfo("Australia/Melbourne"))
        self.assertEqual(self.grant(awarded_on=today).status, "created")
        self.assertIsInstance(today, date)
