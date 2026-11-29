from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from integrations.models import GoogleConnection, UserIntegration

from roo.models import (
    BoostPostAdmission,
    CoworkingBooking,
    Ledger,
    MeetingRoom,
    MeetingRoomBooking,
    PointsAccount,
    PointsAdmin,
)


User = get_user_model()


class MergePairTests(TestCase):
    def setUp(self):
        self.source = User.objects.create_user(
            email="anu.ganugapati@gmail.com", slack_id="USOURCE", first_name="Anurag"
        )
        self.target = User.objects.create_user(
            email="anu@statdoctor.net", slack_id="UTARGET", first_name="Anu"
        )

    def run_merge(self, *args):
        out = StringIO()
        call_command(
            "cleanup_users",
            "--source-slack-id=USOURCE",
            "--target-slack-id=UTARGET",
            *args,
            stdout=out,
        )
        return out.getvalue()

    def make_ledger(self, user, key, delta=10):
        return Ledger.objects.create(
            user=user, delta=delta, kind="EARN", source="MANUAL", idempotency_key=key
        )

    def make_boost(self, user, suffix):
        return BoostPostAdmission.objects.create(
            submission_key="sub-%s" % suffix,
            workspace_id="T1",
            channel_id="C1",
            root_message_ts="ts-%s" % suffix,
            poster_slack_id=user.slack_id,
            user=user,
            social_post_url="https://example.com/%s" % suffix,
            status="approved",
        )

    def test_dry_run_changes_nothing(self):
        self.make_ledger(self.source, "k1")

        output = self.run_merge()

        self.assertIn("Dry run", output)
        self.assertTrue(User.objects.filter(slack_id="USOURCE").exists())
        self.assertEqual(Ledger.objects.filter(user=self.source).count(), 1)

    def test_dry_run_lists_related_rows(self):
        self.make_ledger(self.source, "k1")
        self.make_boost(self.source, "a")

        output = self.run_merge()

        self.assertIn("roo.Ledger: 1", output)
        self.assertIn("roo.BoostPostAdmission: 1", output)

    def test_commit_moves_ledger_and_deletes_source(self):
        self.make_ledger(self.source, "k1")
        self.make_ledger(self.source, "k2")

        self.run_merge("--commit")

        self.assertFalse(User.objects.filter(slack_id="USOURCE").exists())
        self.assertEqual(Ledger.objects.filter(user=self.target).count(), 2)

    def test_commit_moves_boost_post_admissions(self):
        boost = self.make_boost(self.source, "a")

        self.run_merge("--commit")

        boost.refresh_from_db()
        self.assertEqual(boost.user_id, self.target.id)

    def test_commit_moves_coworking_bookings(self):
        booking = CoworkingBooking.objects.create(
            user=self.source, date=date(2026, 9, 1), points_cost=8
        )

        self.run_merge("--commit")

        booking.refresh_from_db()
        self.assertEqual(booking.user_id, self.target.id)

    def test_points_accounts_are_summed(self):
        PointsAccount.objects.create(
            user=self.source,
            balance=140,
            lifetime_earned=188,
            balance_microroo=140_000_000,
            earned_balance_microroo=130_000_000,
            purchased_topup_balance_microroo=10_000_000,
            lifetime_earned_microroo=188_000_000,
            lifetime_purchased_topup_microroo=10_000_000,
            lifetime_spent_microroo=58_000_000,
            microroo_initialized=True,
        )
        PointsAccount.objects.create(
            user=self.target,
            balance=142,
            lifetime_earned=178,
            balance_microroo=142_000_000,
            earned_balance_microroo=122_000_000,
            purchased_topup_balance_microroo=20_000_000,
            lifetime_earned_microroo=178_000_000,
            lifetime_purchased_topup_microroo=20_000_000,
            lifetime_spent_microroo=56_000_000,
            microroo_initialized=True,
        )

        self.run_merge("--commit")

        account = PointsAccount.objects.get(user=self.target)
        self.assertEqual(account.balance, 282)
        self.assertEqual(account.lifetime_earned, 366)
        self.assertEqual(account.purchased_topup_balance_microroo, 30_000_000)
        self.assertEqual(PointsAccount.objects.count(), 1)

    def test_duplicate_points_admin_row_is_removed(self):
        PointsAdmin.objects.create(slack_user_id="USOURCE", user=self.source, role="committee")
        PointsAdmin.objects.create(slack_user_id="UTARGET", user=self.target, role="committee")

        self.run_merge("--commit")

        self.assertFalse(PointsAdmin.objects.filter(slack_user_id="USOURCE").exists())
        self.assertTrue(PointsAdmin.objects.filter(slack_user_id="UTARGET").exists())

    def test_target_keeps_its_own_slack_id(self):
        self.run_merge("--commit")

        self.target.refresh_from_db()
        self.assertEqual(self.target.slack_id, "UTARGET")

    def test_commit_refuses_unhandled_cascade_relation_without_partial_merge(self):
        room = MeetingRoom.objects.create(slug="merge-guard", name="Merge Guard")
        starts_at = timezone.now() + timedelta(days=1)
        booking = MeetingRoomBooking.objects.create(
            room=room,
            user=self.source,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=1),
            points_cost=1,
            client_request_id=uuid4(),
            requested_by_slack_id="USOURCE",
        )
        self.make_ledger(self.source, "merge-guard-ledger")

        with self.assertRaisesMessage(
            CommandError,
            "roo.MeetingRoomBooking.user=1",
        ):
            self.run_merge("--commit")

        self.source.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(self.source.slack_id, "USOURCE")
        self.assertEqual(booking.user_id, self.source.pk)
        self.assertEqual(Ledger.objects.filter(user=self.source).count(), 1)
        self.assertEqual(Ledger.objects.filter(user=self.target).count(), 0)

    def test_commit_refuses_unhandled_integration_relation(self):
        connection = GoogleConnection.objects.create(
            user=self.source,
            google_email="source@example.com",
            refresh_token="encrypted-test-token",
            scope="openid email",
        )

        with self.assertRaisesMessage(
            CommandError,
            "integrations.GoogleConnection.user=1",
        ):
            self.run_merge("--commit")

        self.assertTrue(User.objects.filter(pk=self.source.pk).exists())
        connection.refresh_from_db()
        self.assertEqual(connection.user_id, self.source.pk)

    def test_commit_refuses_forward_permission_membership(self):
        group = Group.objects.create(name="merge-source-privilege")
        self.source.groups.add(group)
        self.make_ledger(self.source, "merge-group-ledger")

        with self.assertRaisesMessage(
            CommandError,
            "core.User.groups=1",
        ):
            self.run_merge("--commit")

        self.source.refresh_from_db()
        self.target.refresh_from_db()
        self.assertTrue(self.source.groups.filter(pk=group.pk).exists())
        self.assertFalse(self.target.groups.filter(pk=group.pk).exists())
        self.assertEqual(Ledger.objects.filter(user=self.source).count(), 1)
        self.assertEqual(Ledger.objects.filter(user=self.target).count(), 0)

    def test_bulk_commit_exits_nonzero_when_a_merge_is_refused(self):
        connection = GoogleConnection.objects.create(
            user=self.source,
            google_email="bulk-source@example.com",
            refresh_token="encrypted-test-token",
            scope="openid email",
        )

        with (
            patch(
                "core.management.commands.cleanup_users."
                "SlackService.get_user_profile",
                side_effect=lambda slack_id: {
                    "email": self.target.email
                    if slack_id == "USOURCE"
                    else self.target.email
                },
            ),
            self.assertRaisesMessage(
                CommandError,
                "User cleanup left unresolved committed merges",
            ),
        ):
            call_command("cleanup_users", "--commit", stdout=StringIO())

        self.assertTrue(User.objects.filter(pk=self.source.pk).exists())
        connection.refresh_from_db()
        self.assertEqual(connection.user_id, self.source.pk)
    def test_commit_refuses_source_github_installation(self):
        from integrations.models import GitHubInstallation

        installation = GitHubInstallation.objects.create(
            user=self.source,
            installation_id="12345",
            account_login="source-owner",
        )

        with self.assertRaisesMessage(CommandError, "external identity state"):
            self.run_merge("--commit")

        self.assertTrue(User.objects.filter(pk=self.source.pk).exists())
        self.assertTrue(GitHubInstallation.objects.filter(pk=installation.pk).exists())

    def test_commit_refuses_source_content_factory_actor_references(self):
        from content_factory.models import ContentFactoryJob, OrganizationContentConfig
        from organizations.models import Organization

        actor_id = f"mlai_user:{self.source.pk}"
        organization = Organization.objects.create(
            name="Source Identity Co",
            domain="source-identity.example",
        )
        config = OrganizationContentConfig.objects.create(
            organization=organization,
            connected_slack_user_id=f"\t{actor_id}\n",
        )
        job = ContentFactoryJob.objects.create(
            job_id="source-identity-job",
            slack_user_id="unrelated",
            domain=organization.domain,
            request_meta={"nested": {"requested_by_slack_user_id": actor_id}},
        )

        with self.assertRaisesMessage(CommandError, "external identity state"):
            self.run_merge("--commit")

        self.assertTrue(User.objects.filter(pk=self.source.pk).exists())
        self.assertEqual(
            OrganizationContentConfig.objects.get(pk=config.pk).connected_slack_user_id,
            f"\t{actor_id}\n",
        )
        self.assertEqual(
            ContentFactoryJob.objects.get(pk=job.pk).request_meta["nested"][
                "requested_by_slack_user_id"
            ],
            actor_id,
        )

    def test_requires_both_ids(self):
        with self.assertRaises(CommandError):
            call_command("cleanup_users", "--source-slack-id=USOURCE", stdout=StringIO())

    def test_rejects_merging_a_user_into_itself(self):
        with self.assertRaises(CommandError):
            call_command(
                "cleanup_users",
                "--source-slack-id=USOURCE",
                "--target-slack-id=USOURCE",
                stdout=StringIO(),
            )

    def test_unknown_slack_id_is_an_error(self):
        with self.assertRaises(CommandError):
            call_command(
                "cleanup_users",
                "--source-slack-id=UNOPE",
                "--target-slack-id=UTARGET",
                stdout=StringIO(),
            )

    def test_merge_retries_whole_transaction_after_deadlock(self):
        from core.management.commands.cleanup_users import Command

        error = OperationalError("deadlock detected")
        error.pgcode = "40P01"
        command = Command()
        with (
            patch.object(
                command,
                "merge_users",
                side_effect=[error, None],
            ) as merge_users,
            patch("core.management.commands.cleanup_users.time.sleep") as sleep,
        ):
            command.merge_users_with_retry(
                source_id=self.source.pk,
                target_id=self.target.pk,
            )

        self.assertEqual(merge_users.call_count, 2)
        sleep.assert_called_once_with(0.05)


class SlackEmailReconciliationTests(TestCase):
    def test_commit_links_matching_email_user_without_duplicate_principal(self):
        target = User.objects.create_user(email="member@example.com")
        UserIntegration.objects.create(slack_user_id="UDIRECT")

        with patch(
            "core.management.commands.reconcile_slack_users_by_email."
            "SlackService.get_user_profile",
            return_value={"email": target.email},
        ):
            call_command(
                "reconcile_slack_users_by_email",
                "--commit",
                stdout=StringIO(),
            )

        target.refresh_from_db()
        self.assertEqual(target.slack_id, "UDIRECT")

    def test_commit_merges_slack_principal_into_matching_email_principal(self):
        source = User.objects.create_user(
            email="USOURCE@slack.placeholder.com",
            slack_id="USOURCE",
        )
        target = User.objects.create_user(email="member@example.com")
        booking = CoworkingBooking.objects.create(
            user=source,
            date=date(2026, 9, 2),
            points_cost=8,
        )

        with patch(
            "core.management.commands.reconcile_slack_users_by_email."
            "SlackService.get_user_profile",
            return_value={"email": target.email},
        ):
            call_command(
                "reconcile_slack_users_by_email",
                "--commit",
                stdout=StringIO(),
            )

        self.assertFalse(User.objects.filter(pk=source.pk).exists())
        target.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(target.slack_id, "USOURCE")
        self.assertEqual(booking.user_id, target.pk)

    def test_commit_exits_nonzero_when_durable_merge_fails(self):
        User.objects.create_user(
            email="USOURCE@slack.placeholder.com",
            slack_id="USOURCE",
        )
        target = User.objects.create_user(email="member@example.com")

        with (
            patch(
                "core.management.commands.reconcile_slack_users_by_email."
                "SlackService.get_user_profile",
                return_value={"email": target.email},
            ),
            patch(
                "core.management.commands.reconcile_slack_users_by_email."
                "CleanupUsersCommand.merge_users_with_retry",
                side_effect=ValueError("ambiguous ownership"),
            ),
            self.assertRaises(CommandError),
        ):
            call_command(
                "reconcile_slack_users_by_email",
                "--commit",
                stdout=StringIO(),
            )

    def test_commit_refuses_duplicate_with_unhandled_history(self):
        source = User.objects.create_user(
            email="USOURCE@slack.placeholder.com",
            slack_id="USOURCE",
        )
        target = User.objects.create_user(email="member@example.com")
        connection = GoogleConnection.objects.create(
            user=source,
            google_email="source@example.com",
            refresh_token="encrypted-test-token",
            scope="openid email",
        )

        with (
            patch(
                "core.management.commands.reconcile_slack_users_by_email."
                "SlackService.get_user_profile",
                return_value={"email": target.email},
            ),
            self.assertRaisesMessage(
                CommandError,
                "integrations.GoogleConnection.user=1",
            ),
        ):
            call_command(
                "reconcile_slack_users_by_email",
                "--commit",
                stdout=StringIO(),
            )

        source.refresh_from_db()
        target.refresh_from_db()
        connection.refresh_from_db()
        self.assertEqual(source.slack_id, "USOURCE")
        self.assertIsNone(target.slack_id)
        self.assertEqual(connection.user_id, source.pk)

    def test_commit_exits_nonzero_on_conflicting_target_slack_identity(self):
        User.objects.create_user(
            email="USOURCE@slack.placeholder.com",
            slack_id="USOURCE",
        )
        target = User.objects.create_user(
            email="member@example.com",
            slack_id="UOTHER",
        )

        with (
            patch(
                "core.management.commands.reconcile_slack_users_by_email."
                "SlackService.get_user_profile",
                side_effect=lambda slack_id: {
                    "email": target.email
                    if slack_id == "USOURCE"
                    else "other@example.com"
                },
            ),
            self.assertRaises(CommandError),
        ):
            call_command(
                "reconcile_slack_users_by_email",
                "--commit",
                stdout=StringIO(),
            )


class BadgeAndStaffRowMergeTests(TestCase):
    """Badge rows and the staff report rows never block a merge (spec 2.5)."""

    COMMUNITY = "badge-merge-tests"

    def setUp(self):
        self.source = User.objects.create_user(email="badge-source@example.test", slack_id="USOURCE")
        self.target = User.objects.create_user(email="badge-target@example.test", slack_id="UTARGET")
        self.other = User.objects.create_user(email="badge-other@example.test")

    def run_merge(self):
        call_command(
            "cleanup_users", "--source-slack-id=USOURCE", "--target-slack-id=UTARGET", "--commit",
            stdout=StringIO(),
        )

    def row(self, user, key, kind, status="awarded", **metadata):
        from community_chat.volunteer.models import VolunteerSourceReceipt

        return VolunteerSourceReceipt.objects.create(
            community=self.COMMUNITY, actor=user, source_key=key, origin="volunteer_badges", kind=kind,
            status=status, metadata=metadata, occurred_at=timezone.now(),
        )

    def grant(self, user, badge, **metadata):
        metadata.setdefault("public_reason", "Helped out.")
        return self.row(user, f"volunteer-badge:{user.pk}:{badge}", "badge_grant", badge_id=badge, **metadata)

    def tier(self, user, badge, threshold, **metadata):
        return self.row(user, f"volunteer-badge-tier:{user.pk}:{badge}:{threshold}", "badge_tier",
                        badge_id=badge, threshold=threshold, **metadata)

    def proposal(self, user, badge, number, status="proposed", **metadata):
        return self.row(user, f"volunteer-badge-proposal:{user.pk}:{badge}:{number}", "badge_proposal",
                        status=status, badge_id=badge, **metadata)

    def test_auto_plus_join_rows_and_linked_guesses_move_to_the_target(self):
        from datetime import datetime, timezone as dt_timezone

        from community_chat.tests import badge_rule_factories as f
        from generic_hackathons.models import GenericHackathonTeamJoin
        from hospital.models import TeamJoin

        early = datetime(2026, 3, 1, tzinfo=dt_timezone.utc)
        late = datetime(2026, 5, 1, tzinfo=dt_timezone.utc)
        shared, own, ward = f.generic_team(), f.generic_team(), f.hospital_team()
        GenericHackathonTeamJoin.objects.create(team=shared, user=self.source, joined_at=early)
        kept = GenericHackathonTeamJoin.objects.create(team=shared, user=self.target, joined_at=late)
        GenericHackathonTeamJoin.objects.create(team=own, user=self.source, joined_at=late)
        TeamJoin.objects.create(team=ward, user=self.source, joined_at=early)
        guess = f.sim_guess(self.source, early)
        self.run_merge()
        joins = sorted(GenericHackathonTeamJoin.objects.values_list("team_id", "user_id", "joined_at"))
        self.assertEqual(joins, sorted([(shared.pk, self.target.pk, early), (own.pk, self.target.pk, late)]))
        self.assertEqual(GenericHackathonTeamJoin.objects.get(team=shared).pk, kept.pk)
        self.assertEqual(list(TeamJoin.objects.values_list("user_id", flat=True)), [self.target.pk])
        guess.refresh_from_db()
        self.assertEqual(guess.user_id, self.target.pk)

    def test_auto_plus_photo_choice_moves_only_when_the_target_has_none(self):
        from datetime import datetime, timezone as dt_timezone

        from community_chat.volunteer.models import MemberPhotoChoice

        at = datetime(2026, 3, 1, tzinfo=dt_timezone.utc)
        MemberPhotoChoice.objects.create(user=self.source, chosen_at=at)
        self.run_merge()
        self.assertEqual(list(MemberPhotoChoice.objects.values_list("user_id", "chosen_at")), [(self.target.pk, at)])

    def test_auto_plus_photo_choice_of_the_target_is_kept(self):
        from datetime import datetime, timezone as dt_timezone

        from community_chat.volunteer.models import MemberPhotoChoice

        early = datetime(2026, 3, 1, tzinfo=dt_timezone.utc)
        late = datetime(2026, 5, 1, tzinfo=dt_timezone.utc)
        MemberPhotoChoice.objects.create(user=self.source, chosen_at=late)
        MemberPhotoChoice.objects.create(user=self.target, chosen_at=early)
        self.run_merge()
        self.assertEqual(list(MemberPhotoChoice.objects.values_list("user_id", "chosen_at")), [(self.target.pk, early)])

    def test_daily_badge_reports_point_at_the_target_without_duplicates(self):
        from community_chat.tests.test_deletion_account import digest_payload
        from community_chat.volunteer.models import BadgeDigestRun

        source, target = self.source.pk, self.target.pk
        run = BadgeDigestRun.objects.create(community=self.COMMUNITY, local_date=timezone.localdate(),
                                            mode="shadow", complete=True, payload=digest_payload(source, target))
        self.run_merge()
        run.refresh_from_db()
        self.assertNotIn(str(source), run.payload["people"])
        self.assertIn(str(target), run.payload["people"])
        sections = run.payload["sections"]
        self.assertEqual(sections["new_badges"]["groups"][0]["members"], [dict(user_id=target, tier=None)])
        self.assertEqual(sections["new_badges"]["total"], 1)
        self.assertEqual([row["user_id"] for row in sections["revoked"]["rows"]], [target])
        self.assertNotIn(f"'user_id': {source}", repr(run.payload))

    def test_badge_rows_move_dedupe_and_keep_the_earliest_award(self):
        from community_chat.volunteer.models import VolunteerSourceReceipt

        only_source = self.grant(self.source, "event.crew", source="auto", awarded_on="2026-03-01")
        earlier = self.grant(self.source, "build.bug", source="approval", awarded_on="2026-01-05")
        later = self.grant(self.target, "build.bug", source="approval", awarded_on="2026-02-05")
        kept_tier = self.tier(self.target, "event.crew", 5, awarded_on="2026-03-01")
        dropped_tier = self.tier(self.source, "event.crew", 5, awarded_on="2026-04-01")
        approved = self.proposal(self.source, "event.lead", 1, status="awarded")
        self.grant(self.source, "event.lead", source="approval", proposal_key=approved.source_key)
        self.proposal(self.target, "event.speak", 1)
        duplicate_open = self.proposal(self.source, "event.speak", 1)
        nominated = self.grant(self.other, "build.qa", nominated_by=self.source.pk, approved_by=self.target.pk)

        self.run_merge()

        self.assertFalse(User.objects.filter(pk=self.source.pk).exists())
        rows = {row.pk: row for row in VolunteerSourceReceipt.objects.filter(community=self.COMMUNITY)}
        t = self.target.pk
        self.assertEqual(rows[only_source.pk].source_key, f"volunteer-badge:{t}:event.crew")
        self.assertEqual(rows[earlier.pk].source_key, f"volunteer-badge:{t}:build.bug")
        self.assertEqual(rows[earlier.pk].status, "awarded")
        self.assertEqual(rows[later.pk].status, "revoked")
        self.assertEqual(rows[later.pk].metadata["revoked_reason"], "account_merge")
        self.assertEqual(rows[later.pk].source_key, f"volunteer-badge-merged:{t}:{later.pk}")
        self.assertEqual(rows[kept_tier.pk].source_key, f"volunteer-badge-tier:{t}:event.crew:5")
        self.assertEqual((rows[dropped_tier.pk].status, rows[dropped_tier.pk].actor_id), ("revoked", t))
        self.assertEqual(rows[approved.pk].source_key, f"volunteer-badge-proposal:{t}:event.lead:1")
        lead = VolunteerSourceReceipt.objects.get(source_key=f"volunteer-badge:{t}:event.lead")
        self.assertEqual(lead.metadata["proposal_key"], rows[approved.pk].source_key)
        self.assertEqual(rows[duplicate_open.pk].source_key, f"volunteer-badge-proposal:{t}:event.speak:2")
        self.assertEqual(rows[duplicate_open.pk].status, "skipped")
        self.assertEqual(rows[nominated.pk].metadata["nominated_by"], t)
        self.assertEqual(rows[nominated.pk].metadata["approved_by"], t)
        self.assertFalse(any(row.actor_id == self.source.pk for row in rows.values()))
        awarded = VolunteerSourceReceipt.objects.filter(actor=self.target, kind="badge_grant", status="awarded")
        self.assertEqual(
            sorted(awarded.values_list("metadata__badge_id", flat=True)), ["build.bug", "event.crew", "event.lead"],
        )

    def test_staff_report_rows_move_or_are_dropped(self):
        from roo.models import CommitteePortfolioMembership, StaffDigestDelivery, StaffNotificationSubscription

        subscription = StaffNotificationSubscription.objects.create(
            user=self.source, notification="badge_digest", enabled=True, source="opt_in", updated_by=self.source,
        )
        edited = StaffNotificationSubscription.objects.create(
            user=self.other, notification="badge_digest", source="opt_in", updated_by=self.source,
        )
        StaffDigestDelivery.objects.create(
            recipient=self.source, notification="badge_digest", local_date=date(2026, 11, 1),
            idempotency_key=f"staff-digest:badges:{self.source.pk}:2026-11-01",
        )
        admin = PointsAdmin.objects.create(slack_user_id="UOTHER", user=self.other, role="committee")
        membership = CommitteePortfolioMembership.objects.create(
            points_admin=admin, portfolio="community", added_by=self.source, ended_by=self.source,
            ended_at=timezone.now(),
        )

        self.run_merge()

        subscription.refresh_from_db()
        edited.refresh_from_db()
        membership.refresh_from_db()
        self.assertEqual((subscription.user_id, subscription.updated_by_id), (self.target.pk, self.target.pk))
        self.assertEqual(edited.updated_by_id, self.target.pk)
        self.assertFalse(StaffDigestDelivery.objects.exists())
        self.assertEqual((membership.added_by_id, membership.ended_by_id), (self.target.pk, self.target.pk))

    def test_the_targets_own_subscription_wins(self):
        from roo.models import StaffNotificationSubscription

        StaffNotificationSubscription.objects.create(user=self.source, notification="badge_digest", source="opt_in")
        kept = StaffNotificationSubscription.objects.create(
            user=self.target, notification="badge_digest", enabled=True, source="opt_in",
        )

        self.run_merge()

        self.assertEqual(list(StaffNotificationSubscription.objects.values_list("pk", flat=True)), [kept.pk])

    def test_portfolios_move_with_a_moved_admin_row(self):
        from roo.models import CommitteePortfolioMembership

        admin = PointsAdmin.objects.create(slack_user_id="USOURCE", user=self.source, portfolio="community")
        CommitteePortfolioMembership.objects.create(points_admin=admin, portfolio="community")

        self.run_merge()

        admin.refresh_from_db()
        self.assertEqual(admin.user_id, self.target.pk)
        self.assertEqual(admin.portfolio_memberships.filter(ended_at__isnull=True).count(), 1)

    def test_portfolios_are_copied_when_the_target_is_already_an_admin(self):
        from roo.models import CommitteePortfolioMembership

        source_admin = PointsAdmin.objects.create(slack_user_id="USOURCE", user=self.source, portfolio="community")
        target_admin = PointsAdmin.objects.create(slack_user_id="UTARGET", user=self.target, portfolio="events")
        CommitteePortfolioMembership.objects.create(points_admin=source_admin, portfolio="community", is_lead=True)
        CommitteePortfolioMembership.objects.create(points_admin=source_admin, portfolio="events")
        CommitteePortfolioMembership.objects.create(points_admin=target_admin, portfolio="events")

        self.run_merge()

        active = CommitteePortfolioMembership.objects.filter(ended_at__isnull=True)
        self.assertEqual(
            sorted(active.values_list("points_admin_id", "portfolio", "is_lead")),
            [(target_admin.pk, "community", True), (target_admin.pk, "events", False)],
        )
        source_admin.refresh_from_db()
        self.assertEqual(
            (source_admin.user_id, source_admin.is_active, source_admin.portfolio), (None, False, None),
        )
        self.assertEqual(source_admin.portfolio_memberships.filter(ended_at__isnull=False).count(), 2)
        self.assertFalse(User.objects.filter(pk=self.source.pk).exists())

    def test_volunteer_state_still_blocks_and_nothing_moves(self):
        from community_chat.volunteer.models import VolunteerMemberState, VolunteerSourceReceipt

        VolunteerMemberState.objects.create(community=self.COMMUNITY, user=self.source, historical_ledger_cutoff=0)
        grant = self.grant(self.source, "event.crew", source="auto")

        with self.assertRaises(CommandError) as refused:
            self.run_merge()

        self.assertEqual(
            str(refused.exception),
            "Refusing to delete merge source because durable user relations remain unhandled: "
            "community_chat.VolunteerMemberState.user=1",
        )
        grant.refresh_from_db()
        self.assertEqual((grant.actor_id, grant.source_key), (self.source.pk, f"volunteer-badge:{self.source.pk}:event.crew"))
        self.assertEqual(VolunteerSourceReceipt.objects.filter(actor=self.target).count(), 0)

    def test_a_profile_publication_still_blocks(self):
        self.row(self.source, f"volunteer-profile:{self.source.pk}", "profile_publication", status="published")

        with self.assertRaisesMessage(CommandError, "community_chat.VolunteerSourceReceipt.actor=1"):
            self.run_merge()
