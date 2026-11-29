"""Whole-account removal is conditional on verified evidence and reviewed relations."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from community_chat import deletion_tasks
from community_chat.deletion_account import AccountErasureBlocked, finish_account
from community_chat.models import (
    AccountDeletionRequest,
    CommunityChatChallenge,
    CommunityChatDevice,
    CommunityChatInviteAudit,
    DeviceBindingStatus,
)
from community_chat.volunteer.models import VolunteerMemberState, VolunteerSourceReceipt
from core.models import PasswordResetChallenge, PasswordResetEmailDelivery, UserEmailAlias
from system_email.models import SystemEmail


class AccountErasureTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="delete-account@example.test")
        self.other = get_user_model().objects.create_user(email="other-account@example.test")
        self.case = AccountDeletionRequest.objects.create(
            user=self.user, scope=AccountDeletionRequest.Scope.ACCOUNT, policy_version="fixture",
        )
        deletion_tasks.schedule_deletion(self.case)

    def verify_prerequisites(self):
        for target in deletion_tasks.CHAT_TARGETS:
            task = deletion_tasks.claim_task(self.case.tasks.get(target=target).pk)
            self.assertTrue(deletion_tasks.complete_task(
                task.pk, attempt=task.attempts,
                verified_counts={"remaining_rows": 0, "verified_targets": 1},
            ))

    def test_erases_protected_identity_rows_and_leaves_an_unlinked_receipt(self):
        deadline = timezone.now() + timedelta(hours=1)
        device = CommunityChatDevice.objects.create(
            user=self.user, revoked_by=self.user, public_key="a" * 64, status=DeviceBindingStatus.REVOKED,
        )
        challenge = CommunityChatChallenge.objects.create(
            user=self.user, public_key=device.public_key, installation_id=device.installation_id,
            expires_at=deadline, nonce_hash="f" * 64,
        )
        invite = CommunityChatInviteAudit.objects.create(device=device, challenge=challenge, expires_at=deadline)
        reset = PasswordResetChallenge.objects.create(user=self.user, expires_at=deadline, secret_hash="b" * 64)
        delivery = PasswordResetEmailDelivery.objects.create(challenge=reset, encrypted_reset_link="synthetic")
        UserEmailAlias.objects.create(user=self.user, email="alias-for-deletion@example.test")
        retained = CommunityChatDevice.objects.create(user=self.other, public_key="e" * 64)
        user_id = self.user.pk
        log = SystemEmail.objects.create(
            user_id=user_id, to_email=self.user.email, message_key="chat_sign_in_code",
            category="auth", idempotency_key="synthetic-auth-case", provider="fixture",
        )

        with self.assertRaisesMessage(AccountErasureBlocked, "Verify all Chat"):
            finish_account(self.case.pk, apply=True)
        self.verify_prerequisites()
        self.assertEqual(finish_account(self.case.pk)["status"], "ready_for_review")
        self.assertTrue(CommunityChatInviteAudit.objects.filter(pk=invite.pk).exists())
        self.assertEqual(finish_account(self.case.pk, apply=True)["status"], "completed")
        self.assertEqual(finish_account(self.case.pk, apply=True)["status"], "already_completed")
        for row in [device, challenge, invite, reset, delivery]:
            self.assertFalse(type(row).objects.filter(pk=row.pk).exists())
        self.assertFalse(UserEmailAlias.objects.filter(user_id=user_id).exists())
        self.assertFalse(get_user_model().objects.filter(pk=user_id).exists())
        self.assertTrue(CommunityChatDevice.objects.filter(pk=retained.pk).exists())
        log.refresh_from_db()
        self.assertEqual(log.to_email, "")
        self.assertIsNone(log.user_id)
        self.case.refresh_from_db()
        self.assertIsNone(self.case.user_id)
        self.assertEqual(self.case.status, AccountDeletionRequest.Status.COMPLETED)

    def test_preserves_another_accounts_device_when_actor_is_departing(self):
        self.verify_prerequisites()
        device = CommunityChatDevice.objects.create(
            user=self.other, revoked_by=self.user, public_key="e" * 64, status=DeviceBindingStatus.REVOKED,
        )
        with self.assertRaises(AccountErasureBlocked) as blocked:
            finish_account(self.case.pk, apply=True)
        self.assertIn("community_chat.communitychatdevice.revoked_by", blocked.exception.dependencies)
        device.refresh_from_db()
        self.assertEqual(device.revoked_by_id, self.user.pk)
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())

    def test_indirect_dependency_rolls_back_earlier_identity_cleanup(self):
        from agent_runtime.models import AgentInstallation

        self.verify_prerequisites()
        device = CommunityChatDevice.objects.create(
            user=self.user, public_key="a" * 64, status=DeviceBindingStatus.REVOKED,
        )
        challenge = CommunityChatChallenge.objects.create(
            user=self.user, public_key=device.public_key, installation_id=device.installation_id,
            expires_at=timezone.now(), nonce_hash="c" * 64,
        )
        protected = AgentInstallation.objects.create(
            owner=self.other, owner_device=device, name="Protected installation",
        )
        with self.assertRaises(AccountErasureBlocked) as blocked:
            finish_account(self.case.pk, apply=True)
        self.assertIn("agent_runtime.agentinstallation", blocked.exception.dependencies)
        self.assertTrue(CommunityChatChallenge.objects.filter(pk=challenge.pk).exists())
        self.assertTrue(AgentInstallation.objects.filter(pk=protected.pk).exists())
        self.case.refresh_from_db()
        self.assertIsNone(self.case.completed_at)
        self.assertEqual(self.case.user_id, self.user.pk)


class BadgeAndStaffRowErasureTests(TestCase):
    """Badge rows and the staff report rows have a reviewed disposition (spec 2.5)."""

    COMMUNITY = "badge-erasure-tests"

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="delete-badges@example.test")
        self.other = get_user_model().objects.create_user(email="keep-badges@example.test")
        self.case = AccountDeletionRequest.objects.create(
            user=self.user, scope=AccountDeletionRequest.Scope.ACCOUNT, policy_version="fixture",
        )
        deletion_tasks.schedule_deletion(self.case)
        for target in deletion_tasks.CHAT_TARGETS:
            task = deletion_tasks.claim_task(self.case.tasks.get(target=target).pk)
            deletion_tasks.complete_task(task.pk, attempt=task.attempts,
                                         verified_counts={"remaining_rows": 0, "verified_targets": 1})

    def row(self, user, key, kind, status="awarded", **metadata):
        return VolunteerSourceReceipt.objects.create(
            community=self.COMMUNITY, actor=user, source_key=key, origin="volunteer_badges", kind=kind,
            status=status, metadata=metadata, occurred_at=timezone.now(),
        )

    def test_badge_and_staff_report_rows_no_longer_block_erasure(self):
        from roo.models import (
            CommitteePortfolioMembership, PointsAdmin, StaffDigestDelivery, StaffNotificationSubscription,
        )

        uid = self.user.pk
        self.row(self.user, f"volunteer-badge:{uid}:event.crew", "badge_grant", badge_id="event.crew")
        self.row(self.user, f"volunteer-badge-tier:{uid}:event.crew:5", "badge_tier", badge_id="event.crew", threshold=5)
        self.row(self.user, f"volunteer-badge-proposal:{uid}:event.lead:1", "badge_proposal", status="skipped")
        nominated = self.row(self.other, f"volunteer-badge:{self.other.pk}:build.qa", "badge_grant",
                             nominated_by=uid, approved_by=uid, badge_id="build.qa")
        StaffNotificationSubscription.objects.create(user=self.user, notification="badge_digest", source="opt_in")
        edited = StaffNotificationSubscription.objects.create(
            user=self.other, notification="badge_digest", source="opt_in", updated_by=self.user,
        )
        StaffDigestDelivery.objects.create(
            recipient=self.user, notification="badge_digest", local_date=timezone.localdate(),
            idempotency_key=f"staff-digest:badges:{uid}:fixture",
        )
        admin = PointsAdmin.objects.create(slack_user_id="UKEEPBADGE", user=self.other)
        membership = CommitteePortfolioMembership.objects.create(
            points_admin=admin, portfolio="community", added_by=self.user, ended_by=self.user, ended_at=timezone.now(),
        )

        self.assertEqual(finish_account(self.case.pk)["status"], "ready_for_review")
        self.assertEqual(finish_account(self.case.pk, apply=True)["status"], "completed")

        self.assertFalse(get_user_model().objects.filter(pk=uid).exists())
        self.assertFalse(VolunteerSourceReceipt.objects.filter(actor_id=uid).exists())
        self.assertFalse(StaffNotificationSubscription.objects.filter(user_id=uid).exists())
        self.assertFalse(StaffDigestDelivery.objects.exists())
        nominated.refresh_from_db()
        edited.refresh_from_db()
        membership.refresh_from_db()
        self.assertEqual((nominated.metadata["nominated_by"], nominated.metadata["approved_by"]), (None, None))
        self.assertIsNone(edited.updated_by_id)
        self.assertEqual((membership.added_by_id, membership.ended_by_id), (None, None))

    def test_erasure_removes_the_member_from_daily_badge_reports(self):
        from community_chat.tests.test_deletion_account import digest_payload
        from community_chat.volunteer.models import BadgeDigestRun

        uid, kept = self.user.pk, self.other.pk
        built = BadgeDigestRun.objects.create(community=self.COMMUNITY, local_date=timezone.localdate(),
                                              mode="shadow", complete=True, payload=digest_payload(uid, kept))
        progress = BadgeDigestRun.objects.create(
            community=self.COMMUNITY, local_date=timezone.localdate() - timedelta(days=1), mode="shadow",
            complete=False, payload=dict(shadow={"hello.attend": dict(total=2, rows=[[uid, None, "2026-11-28"],
                                                                                     [kept, None, "2026-11-28"]])}),
        )
        self.assertEqual(finish_account(self.case.pk, apply=True)["status"], "completed")
        built.refresh_from_db()
        progress.refresh_from_db()
        self.assertNotIn(str(uid), built.payload["people"])
        self.assertIn(str(kept), built.payload["people"])
        sections = built.payload["sections"]
        for name in ("new_badges", "would_have_awarded"):
            self.assertEqual(sections[name]["total"], 1)
            self.assertEqual(sections[name]["groups"][0]["members"], [dict(user_id=kept, tier=None)])
        self.assertEqual([row["user_id"] for row in sections["revoked"]["rows"]], [kept])
        self.assertEqual(sections["revoked"]["total"], 1)
        self.assertEqual(progress.payload["shadow"]["hello.attend"],
                         dict(total=1, rows=[[kept, None, "2026-11-28"]]))
        self.assertNotIn("Synthetic " + str(uid), repr(built.payload))

    def test_auto_plus_join_rows_are_deleted_and_linked_guesses_unlinked(self):
        from community_chat.tests import badge_rule_factories as f
        from community_chat.tests.badge_rule_support import BASE
        from generic_hackathons.models import GenericHackathonTeamJoin
        from hospital.models import TeamJoin

        uid = self.user.pk
        generic, ward = f.generic_team(), f.hospital_team()
        # Joined, then left: only the join time is left behind.
        GenericHackathonTeamJoin.objects.create(team=generic, user=self.user, joined_at=BASE)
        TeamJoin.objects.create(team=ward, user=self.user, joined_at=BASE)
        kept = GenericHackathonTeamJoin.objects.create(team=generic, user=self.other, joined_at=BASE)
        guess = f.sim_guess(self.user, BASE)
        self.assertEqual(finish_account(self.case.pk)["status"], "ready_for_review")
        self.assertEqual(finish_account(self.case.pk, apply=True)["status"], "completed")
        self.assertFalse(GenericHackathonTeamJoin.objects.filter(user_id=uid).exists())
        self.assertFalse(TeamJoin.objects.exists())
        self.assertTrue(GenericHackathonTeamJoin.objects.filter(pk=kept.pk).exists())
        guess.refresh_from_db()
        self.assertIsNone(guess.user_id)

    def test_auto_plus_photo_choice_is_deleted(self):
        from community_chat.tests.badge_rule_support import BASE
        from community_chat.volunteer.models import MemberPhotoChoice

        MemberPhotoChoice.objects.create(user=self.user, chosen_at=BASE)
        kept = MemberPhotoChoice.objects.create(user=self.other, chosen_at=BASE)
        self.assertEqual(finish_account(self.case.pk)["status"], "ready_for_review")
        self.assertEqual(finish_account(self.case.pk, apply=True)["status"], "completed")
        self.assertEqual(list(MemberPhotoChoice.objects.values_list("pk", flat=True)), [kept.pk])

    def test_volunteer_state_is_still_refused_with_the_same_blockers(self):
        VolunteerMemberState.objects.create(community=self.COMMUNITY, user=self.user, historical_ledger_cutoff=0)
        with self.assertRaises(AccountErasureBlocked) as without_badges:
            finish_account(self.case.pk)
        self.row(self.user, f"volunteer-badge:{self.user.pk}:event.crew", "badge_grant", badge_id="event.crew")
        with self.assertRaises(AccountErasureBlocked) as with_badges:
            finish_account(self.case.pk, apply=True)
        self.assertEqual(without_badges.exception.dependencies, ("community_chat.volunteermemberstate.user",))
        self.assertEqual(with_badges.exception.dependencies, without_badges.exception.dependencies)
        self.assertTrue(VolunteerSourceReceipt.objects.filter(actor=self.user).exists())

    def test_other_receipts_still_need_their_own_review(self):
        self.row(self.user, f"volunteer-badge:{self.user.pk}:event.crew", "badge_grant", badge_id="event.crew")
        self.row(self.user, f"volunteer-profile:{self.user.pk}", "profile_publication", status="published")
        with self.assertRaises(AccountErasureBlocked) as blocked:
            finish_account(self.case.pk, apply=True)
        self.assertEqual(blocked.exception.dependencies, ("community_chat.volunteersourcereceipt.actor",))
        self.assertEqual(VolunteerSourceReceipt.objects.filter(actor=self.user).count(), 2)


def digest_payload(*user_ids, tiers=(None,)):
    """A built daily badge report naming ``user_ids`` in every section (synthetic)."""
    members = [dict(user_id=uid, tier=tier) for uid in user_ids for tier in tiers]
    rows = [dict(user_id=uid, badge_id="event.crew", reason="recognition_reversed") for uid in user_ids]
    return dict(
        complete=True, mode="shadow",
        people={str(uid): dict(name=f"Synthetic {uid}", profile_id=f"profile-{uid}") for uid in user_ids},
        sections=dict(
            new_badges=dict(total=len(members), groups=[dict(badge_id="event.crew", total=len(members),
                                                             members=members)]),
            tier_ups=dict(total=0, groups=[]),
            would_have_awarded=dict(total=len(members), groups=[dict(badge_id="hello.attend", total=len(members),
                                                                     members=list(members))]),
            waiting=dict(total=0, rows=[]),
            revoked=dict(total=len(rows), rows=rows),
        ),
    )
