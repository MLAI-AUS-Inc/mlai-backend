"""Admin → Users and teams on PostgreSQL: granting, changing and removing access."""

import uuid

from django.test import TestCase, override_settings

from community_chat import admin_team
from community_chat.volunteer.badges.recipients import digest_recipients
from core.models import User
from crm.models import CrmAuditEvent
from roo.models import CommitteePortfolioMembership, PointsAdmin, StaffNotificationSubscription
from roo.permissions import mlai_admin_role


class AdminTeamDatabaseTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create(email="manager@example.test", first_name="Mia", slack_id="UMANAGER")
        PointsAdmin.objects.create(slack_user_id="UMANAGER", user=self.manager, role="admin")
        self.committee = User.objects.create(email="committee@example.test", first_name="Cal", slack_id="UCOMM")
        self.committee_row = PointsAdmin.objects.create(slack_user_id="UCOMM", user=self.committee, role="committee")
        self.member = User.objects.create(email="member@example.test", first_name="Max")

    def error(self, call, *args, **kwargs):
        with self.assertRaises(admin_team.TeamError) as caught:
            call(*args, **kwargs)
        return caught.exception.code

    def test_list_shows_admins_and_superusers_once_each(self):
        boss = User.objects.create(email="boss@example.test", is_superuser=True, slack_id="UBOSS")
        PointsAdmin.objects.create(slack_user_id="UBOSS", user=boss, role="committee")
        PointsAdmin.objects.create(slack_user_id="UOLD", user=self.member, role="admin", is_active=False)
        team = admin_team.list_team(self.manager)
        emails = [member["email"] for member in team["members"]]
        self.assertEqual(sorted(emails), sorted([boss.email, self.manager.email, self.committee.email]))
        self.assertEqual(team["members"][0]["role"], "superuser")
        self.assertTrue(team["can_manage"])
        self.assertEqual(team["admin_count"], 3)
        self.assertFalse(admin_team.list_team(self.committee)["can_manage"])

    def test_granting_a_new_account_without_slack_creates_a_linked_row(self):
        member = admin_team.grant(self.manager, str(self.member.community_chat_profile_id), "committee", "tech")
        self.assertEqual((member["role"], member["team"], member["admin_access"]), ("committee", "tech", True))
        row = PointsAdmin.objects.get(user=self.member)
        self.assertTrue(row.slack_user_id.startswith("account:"))
        self.assertEqual(row.added_by_slack_id, "UMANAGER")
        self.assertEqual(mlai_admin_role(self.member), "committee")
        audit = CrmAuditEvent.objects.get(target_type="admin_team_member")
        self.assertEqual((audit.actor, audit.detail["change"]), (self.manager, "grant"))

    def test_granting_reactivates_an_old_row_and_adopts_a_new_slack_id(self):
        old = PointsAdmin.objects.create(
            slack_user_id=f"account:{self.member.community_chat_profile_id}", user=self.member,
            role="partner", is_active=False,
        )
        self.member.slack_id = "UNEW"
        self.member.save()
        admin_team.grant(self.manager, str(self.member.community_chat_profile_id), "admin")
        old.refresh_from_db()
        self.assertEqual((old.is_active, old.role, old.slack_user_id), (True, "admin", "UNEW"))
        self.assertEqual(PointsAdmin.objects.filter(user=self.member).count(), 1)

    def test_committee_cannot_change_anyone(self):
        account = str(self.member.community_chat_profile_id)
        self.assertEqual(self.error(admin_team.grant, self.committee, account, "committee"), "not_allowed")
        self.assertEqual(self.error(admin_team.remove, self.committee, self.committee_row.pk), "not_allowed")
        self.assertFalse(PointsAdmin.objects.filter(user=self.member).exists())

    def test_no_self_changes_and_superusers_are_managed_in_django(self):
        own = PointsAdmin.objects.get(user=self.manager)
        self.assertEqual(self.error(admin_team.remove, self.manager, own.pk), "self_change")
        self.assertEqual(self.error(admin_team.update, self.manager, own.pk, role="committee"), "self_change")
        self.assertEqual(admin_team.update(self.manager, own.pk, team="ops")["team"], "ops")
        boss = User.objects.create(email="boss@example.test", is_superuser=True)
        self.assertEqual(
            self.error(admin_team.grant, self.manager, str(boss.community_chat_profile_id), "committee"),
            "superuser_managed",
        )

    def test_role_and_team_changes_and_removal(self):
        member = admin_team.update(self.manager, self.committee_row.pk, role="admin", team="events")
        self.assertEqual((member["role"], member["team"]), ("admin", "events"))
        admin_team.update(self.manager, self.committee_row.pk, team=None)
        self.committee_row.refresh_from_db()
        self.assertIsNone(self.committee_row.portfolio)
        admin_team.remove(self.manager, self.committee_row.pk)
        self.committee_row.refresh_from_db()
        self.assertFalse(self.committee_row.is_active)
        self.assertIsNone(mlai_admin_role(self.committee))
        self.assertEqual(self.error(admin_team.remove, self.manager, self.committee_row.pk), "not_found")
        self.assertEqual(CrmAuditEvent.objects.filter(target_type="admin_team_member").count(), 3)

    def test_the_last_admin_is_never_stranded_while_no_superuser_exists(self):
        own = PointsAdmin.objects.get(user=self.manager)
        self.assertTrue(admin_team._would_strand_admins(own))
        self.assertFalse(admin_team._would_strand_admins(self.committee_row))
        second = User.objects.create(email="second@example.test", slack_id="USECOND")
        second_row = PointsAdmin.objects.create(slack_user_id="USECOND", user=second, role="admin")
        self.assertFalse(admin_team._would_strand_admins(own))
        admin_team.remove(self.manager, second_row.pk)
        self.assertTrue(admin_team._would_strand_admins(own))
        User.objects.create(email="root@example.test", is_superuser=True)
        self.assertFalse(admin_team._would_strand_admins(own))

    def test_search_finds_active_accounts_by_name_or_email(self):
        User.objects.create(email="gone@example.test", first_name="Maxine", is_active=False)
        results = admin_team.search_accounts(self.manager, "max")
        self.assertEqual([r["email"] for r in results], [self.member.email])
        self.assertEqual(admin_team.search_accounts(self.manager, "m"), [])
        self.assertEqual(admin_team.search_accounts(self.manager, "cal")[0]["role"], "committee")


class PortfolioAndDigestDatabaseTests(TestCase):
    """Teams and the Daily badge report (02 §9.3): invariants, permissions and audit."""

    def setUp(self):
        self.manager = User.objects.create(email="lead@example.test", first_name="Mia", slack_id="UMANAGER")
        self.manager_row = PointsAdmin.objects.create(slack_user_id="UMANAGER", user=self.manager, role="admin")
        self.committee = User.objects.create(email="cal@example.test", first_name="Cal", slack_id="UCOMM")
        self.committee_row = PointsAdmin.objects.create(
            slack_user_id="UCOMM", user=self.committee, role="committee", portfolio="events",
        )
        CommitteePortfolioMembership.objects.create(points_admin=self.committee_row, portfolio="events")
        self.other = User.objects.create(email="dee@example.test", first_name="Dee", slack_id="UOTHER")
        self.other_row = PointsAdmin.objects.create(slack_user_id="UOTHER", user=self.other, role="committee")

    def error(self, call, *args, **kwargs):
        with self.assertRaises(admin_team.TeamError) as caught:
            call(*args, **kwargs)
        return caught.exception.code, caught.exception.status

    def active(self, row):
        return sorted(CommitteePortfolioMembership.objects.filter(
            points_admin=row, ended_at__isnull=True,
        ).values_list("portfolio", flat=True))

    def assert_primary_is_a_membership(self, row):
        row.refresh_from_db()
        self.assertTrue(row.portfolio is None or row.portfolio in self.active(row), (row.portfolio, self.active(row)))

    def account(self, user):
        return str(user.community_chat_profile_id)

    def test_teams_replace_the_set_and_keep_the_primary_valid(self):
        member = admin_team.update(self.manager, self.committee_row.pk, teams=["events", "community", "tech"])
        self.assertEqual(self.active(self.committee_row), ["community", "events", "tech"])
        self.assertEqual(member["primary_team"], "events")
        self.assertEqual([team["key"] for team in member["teams"]], ["events", "community", "tech"])
        self.assert_primary_is_a_membership(self.committee_row)
        # Dropping the primary hands it to the first remaining team.
        admin_team.update(self.manager, self.committee_row.pk, teams=["community", "tech"])
        self.committee_row.refresh_from_db()
        self.assertEqual(self.committee_row.portfolio, "community")
        self.assert_primary_is_a_membership(self.committee_row)
        admin_team.update(self.manager, self.committee_row.pk, teams=["community", "tech"], primary_team="tech")
        self.committee_row.refresh_from_db()
        self.assertEqual(self.committee_row.portfolio, "tech")
        ended = CommitteePortfolioMembership.objects.get(points_admin=self.committee_row, portfolio="events")
        self.assertEqual(ended.ended_by, self.manager)
        audit = CrmAuditEvent.objects.filter(target_type="admin_team_member").order_by("pk")
        self.assertEqual([event.detail["changes"] for event in audit], [
            ["portfolio_add", "portfolio_add"], ["portfolio_remove", "primary_team"], ["primary_team"],
        ])
        self.assertEqual(audit[0].detail["after"]["teams"], ["community", "events", "tech"])
        # Nothing to change writes nothing.
        admin_team.update(self.manager, self.committee_row.pk, teams=["tech", "community"])
        self.assertEqual(audit.count(), 3)
        code = self.error(admin_team.update, self.manager, self.committee_row.pk, teams=["tech"], primary_team="ops")
        self.assertEqual(code, ("invalid_team", 400))

    def test_a_single_team_from_an_older_client_sets_the_primary(self):
        admin_team.update(self.manager, self.committee_row.pk, teams=["events", "community"])
        admin_team.update(self.manager, self.committee_row.pk, team="tech")
        self.assertEqual(self.active(self.committee_row), ["community", "tech"])
        self.assert_primary_is_a_membership(self.committee_row)
        admin_team.update(self.manager, self.committee_row.pk, team=None)
        self.committee_row.refresh_from_db()
        self.assertIsNone(self.committee_row.portfolio)
        self.assertEqual(self.active(self.committee_row), ["community"])

    def test_grant_paths_keep_the_invariant(self):
        newcomer = User.objects.create(email="new@example.test", first_name="Nev")
        admin_team.grant(self.manager, self.account(newcomer), "committee", "tech")
        row = PointsAdmin.objects.get(user=newcomer)
        self.assertEqual((row.portfolio, self.active(row)), ("tech", ["tech"]))
        another = User.objects.create(email="another@example.test", first_name="Ana")
        admin_team.grant(self.manager, self.account(another), "committee", teams=["community", "ops"])
        row = PointsAdmin.objects.get(user=another)
        self.assertEqual((row.portfolio, self.active(row)), ("community", ["community", "ops"]))
        # Removal ends every team, so a re-grant with one team gets only that team:
        # the old Community membership (location access) never comes back by itself.
        admin_team.remove(self.manager, row.pk)
        row.refresh_from_db()
        self.assertEqual((row.is_active, row.portfolio, self.active(row)), (False, None, []))
        removal = CrmAuditEvent.objects.filter(target_type="admin_team_member").order_by("pk").last()
        self.assertEqual((removal.detail["before"]["teams"], removal.detail["after"]["teams"]),
                         (["community", "ops"], []))
        self.assertEqual(removal.detail["changes"], ["remove", "portfolio_remove", "portfolio_remove", "primary_team"])
        admin_team.grant(self.manager, self.account(another), "admin", "finance")
        row.refresh_from_db()
        self.assertEqual((row.is_active, row.role, row.portfolio, self.active(row)),
                         (True, "admin", "finance", ["finance"]))
        # An older client that sends no team gets no team back either.
        admin_team.remove(self.manager, row.pk)
        admin_team.grant(self.manager, self.account(another), "committee")
        row.refresh_from_db()
        self.assertEqual((row.portfolio, self.active(row)), (None, []))
        for points_row in PointsAdmin.objects.all():
            self.assert_primary_is_a_membership(points_row)

    def test_committee_cannot_change_teams(self):
        code = self.error(admin_team.update, self.committee, self.committee_row.pk, teams=["community"])
        self.assertEqual(code, ("not_allowed", 403))

    def test_listing_shows_teams_and_report_state_in_bounded_queries(self):
        CommitteePortfolioMembership.objects.create(points_admin=self.other_row, portfolio="community")
        with self.assertNumQueries(8):
            team = admin_team.list_team(self.manager)
        # Flat: more people cost no more queries.
        for number in range(3):
            extra = User.objects.create(email=f"extra{number}@example.test", slack_id=f"UEXTRA{number}")
            PointsAdmin.objects.create(slack_user_id=f"UEXTRA{number}", user=extra, role="committee")
        with self.assertNumQueries(8):
            admin_team.list_team(self.manager)
        self.assertEqual(team["digests"], [{"key": "badge_digest", "label": "Daily badge report"}])
        people = {member["email"]: member for member in team["members"]}
        self.assertEqual(people[self.other.email]["digests"]["badge_digest"], {
            "subscribed": True, "source": "portfolio", "muted": False, "can_change": True, "slack_ready": True,
        })
        self.assertEqual(people[self.committee.email]["digests"]["badge_digest"]["subscribed"], False)
        self.assertEqual(people[self.committee.email]["teams"], [{"key": "events", "is_lead": False}])
        own = {m["email"]: m for m in admin_team.list_team(self.committee)["members"]}
        self.assertTrue(own[self.committee.email]["digests"]["badge_digest"]["can_change"])
        self.assertFalse(own[self.other.email]["digests"]["badge_digest"]["can_change"])

    def test_committee_toggle_only_their_own_report(self):
        member = admin_team.set_digest(self.committee, self.account(self.committee), "badge_digest", True)
        self.assertEqual(member["digests"]["badge_digest"]["source"], "opt_in")
        subscription = StaffNotificationSubscription.objects.get(user=self.committee)
        self.assertEqual((subscription.enabled, subscription.source, subscription.muted_at), (True, "opt_in", None))
        code = self.error(admin_team.set_digest, self.committee, self.account(self.other), "badge_digest", True)
        self.assertEqual(code, ("not_allowed", 403))
        admin_team.set_digest(self.committee, self.account(self.committee), "badge_digest", False)
        subscription.refresh_from_db()
        self.assertFalse(subscription.enabled)
        self.assertIsNotNone(subscription.muted_at)
        changes = [event.detail["change"] for event in CrmAuditEvent.objects.order_by("pk")]
        self.assertEqual(changes, ["digest_subscribe", "digest_unsubscribe"])

    def test_admins_change_anyones_report_and_a_mute_beats_the_portfolio(self):
        CommitteePortfolioMembership.objects.create(points_admin=self.other_row, portfolio="community")
        member = admin_team.set_digest(self.manager, self.account(self.other), "badge_digest", False)
        self.assertEqual(member["digests"]["badge_digest"]["muted"], True)
        self.assertEqual(digest_recipients(), [])
        admin_team.set_digest(self.manager, self.account(self.other), "badge_digest", True)
        subscription = StaffNotificationSubscription.objects.get(user=self.other)
        # Covered by the portfolio: the mute is cleared, no opt-in is recorded.
        self.assertEqual((subscription.enabled, subscription.muted_at), (False, None))
        self.assertEqual([(r.user_id, r.source) for r in digest_recipients()], [(self.other.pk, "portfolio")])

    def test_nobody_but_the_owner_mutes_the_owner(self):
        owner = User.objects.create(email="owner@example.test", is_superuser=True, slack_id="UOWNER")
        with override_settings(BADGE_DIGEST_OWNER_ACCOUNT_IDS={str(owner.pk)}):
            for actor in (self.manager, self.committee):
                code = self.error(admin_team.set_digest, actor, self.account(owner), "badge_digest", False)
                self.assertIn(code, [("owner_protected", 409), ("not_allowed", 403)])
            self.assertEqual(self.error(admin_team.set_digest, self.manager, self.account(owner),
                                        "badge_digest", False), ("owner_protected", 409))
            member = admin_team.set_digest(owner, self.account(owner), "badge_digest", False)
            self.assertTrue(member["digests"]["badge_digest"]["muted"])
            self.assertEqual(digest_recipients(), [])
        # A superuser has no team row: audited against the account.
        audit = CrmAuditEvent.objects.get(target_type="staff_notification")
        self.assertEqual((audit.target_id, audit.detail["change"]), (self.account(owner), "digest_unsubscribe"))

    def test_portfolio_leads_and_partners_are_never_recipients(self):
        for role, slack in (("portfolio_lead", "ULEAD"), ("partner", "UPARTNER")):
            user = User.objects.create(email=f"{role}@example.test", slack_id=slack)
            row = PointsAdmin.objects.create(slack_user_id=slack, user=user, role=role)
            CommitteePortfolioMembership.objects.create(points_admin=row, portfolio="community")
            StaffNotificationSubscription.objects.create(user=user, notification="badge_digest", enabled=True,
                                                         source="opt_in")
            self.assertEqual(self.error(admin_team.set_digest, self.manager, self.account(user),
                                        "badge_digest", True), ("not_eligible", 409))
        self.assertEqual(digest_recipients(), [])

    def test_bad_requests(self):
        account = self.account(self.committee)
        self.assertEqual(self.error(admin_team.set_digest, self.manager, account, "weekly", True),
                         ("invalid_notification", 400))
        self.assertEqual(self.error(admin_team.set_digest, self.manager, account, "badge_digest", "yes"),
                         ("invalid_value", 400))
        self.assertEqual(self.error(admin_team.set_digest, self.manager, str(uuid.uuid4()), "badge_digest", True),
                         ("not_found", 404))


class LocationsAccessDatabaseTests(TestCase):
    """Member progress locations follow the Community portfolio, not the committee role (02 §9.5)."""

    @override_settings(COMMUNITY_CHAT_MEMBER_PROGRESS_LOCATION_ACCOUNT_IDS=set())
    def test_community_portfolio_admins_see_locations(self):
        from community_chat.admin_access import member_progress_capabilities

        user = User.objects.create(email="loc@example.test", slack_id="ULOC")
        row = PointsAdmin.objects.create(slack_user_id="ULOC", user=user, role="admin")
        self.assertEqual(member_progress_capabilities(user), ["member_progress"])
        membership = CommitteePortfolioMembership.objects.create(points_admin=row, portfolio="community")
        self.assertEqual(member_progress_capabilities(user), ["member_progress", "member_progress_locations"])
        membership.ended_at = membership.created_at
        membership.save(update_fields=["ended_at"])
        self.assertEqual(member_progress_capabilities(user), ["member_progress"])
