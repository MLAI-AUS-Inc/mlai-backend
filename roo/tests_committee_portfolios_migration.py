"""Prove the committee-portfolio and badge-engine migrations apply, backfill and reverse.

roo 0051 adds the new portfolio choices, ``CommitteePortfolioMembership`` (with a
backfill of one active membership per active Points Admin whose primary
portfolio is set), ``StaffNotificationSubscription`` and ``StaffDigestDelivery``.
community_chat 0023 adds ``BadgeRuleState``, ``BadgeDigestRun`` and the badge
scan index.
"""

from importlib import import_module

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

ROO_BEFORE = ("roo", "0050_manual_volunteer_time")
ROO_AFTER = ("roo", "0051_committee_portfolios")
CHAT_BEFORE = ("community_chat", "0022_account_deletion_completion_notice")
CHAT_AFTER = ("community_chat", "0023_badge_engine")
NEW_ROO_TABLES = {
    "roo_committeeportfoliomembership", "roo_staffnotificationsubscription", "roo_staffdigestdelivery",
}
NEW_CHAT_TABLES = {"community_chat_badgerulestate", "community_chat_badgedigestrun"}


class CommitteePortfolioMigrationTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.leaf_nodes = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.leaf_nodes)
        super().tearDown()

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate([target])
        return executor.loader.project_state([target]).apps

    def tables(self):
        return set(connection.introspection.table_names())

    def test_backfill_is_idempotent_and_reversible(self):
        apps = self.migrate(ROO_BEFORE)
        self.assertFalse(NEW_ROO_TABLES & self.tables())
        PointsAdmin = apps.get_model("roo", "PointsAdmin")
        active_events = PointsAdmin.objects.create(slack_user_id="U0EVENTS", portfolio="events")
        active_tech = PointsAdmin.objects.create(slack_user_id="U0TECH", portfolio="tech", role="admin")
        PointsAdmin.objects.create(slack_user_id="U0OLD", portfolio="ops", is_active=False)
        PointsAdmin.objects.create(slack_user_id="U0NONE", portfolio=None)
        PointsAdmin.objects.create(slack_user_id="U0BLANK", portfolio="")

        apps = self.migrate(ROO_AFTER)
        self.assertLessEqual(NEW_ROO_TABLES, self.tables())
        Membership = apps.get_model("roo", "CommitteePortfolioMembership")
        self.assertEqual(
            set(Membership.objects.filter(ended_at__isnull=True).values_list("points_admin_id", "portfolio")),
            {(active_events.pk, "events"), (active_tech.pk, "tech")},
        )
        choices = dict(apps.get_model("roo", "PointsAdmin")._meta.get_field("portfolio").choices)
        self.assertEqual(choices["community"], "Community")
        for key in ("partnerships", "governance", "finance"):
            self.assertIn(key, choices)

        module = import_module("roo.migrations.0051_committee_portfolios")
        module.backfill_memberships(apps, None)
        self.assertEqual(Membership.objects.count(), 2)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Membership.objects.create(points_admin_id=active_events.pk, portfolio="events")
        Membership.objects.filter(points_admin_id=active_events.pk).update(ended_at="2026-11-01T00:00:00Z")
        Membership.objects.create(points_admin_id=active_events.pk, portfolio="events")

        apps = self.migrate(ROO_BEFORE)
        self.assertFalse(NEW_ROO_TABLES & self.tables())
        self.assertEqual(apps.get_model("roo", "PointsAdmin").objects.count(), 5)

    def test_staff_tables_enforce_their_unique_keys(self):
        apps = self.migrate(ROO_AFTER)
        User = apps.get_model("core", "User")
        user = User.objects.create(email="portfolio-migration@example.test")
        Subscription = apps.get_model("roo", "StaffNotificationSubscription")
        Delivery = apps.get_model("roo", "StaffDigestDelivery")
        Subscription.objects.create(user=user, notification="badge_digest", enabled=True, source="opt_in")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Subscription.objects.create(user=user, notification="badge_digest", enabled=False, source="opt_in")
        key = f"staff-digest:badges:{user.pk}:2026-11-29"
        Delivery.objects.create(recipient=user, notification="badge_digest", local_date="2026-11-29",
                                idempotency_key=key)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Delivery.objects.create(recipient=user, notification="badge_digest", local_date="2026-11-29",
                                    idempotency_key=key)
        self.assertEqual(Delivery.objects.get(idempotency_key=key).state, "pending")


class BadgeEngineMigrationTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.leaf_nodes = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.leaf_nodes)
        super().tearDown()

    def indexes(self, table):
        with connection.cursor() as cursor:
            return set(connection.introspection.get_constraints(cursor, table))

    def test_0023_adds_rule_state_digest_run_and_index(self):
        executor = MigrationExecutor(connection)
        executor.migrate([CHAT_BEFORE])
        self.assertFalse(NEW_CHAT_TABLES & set(connection.introspection.table_names()))
        self.assertNotIn("vol_badge_scan_idx", self.indexes("community_chat_volunteersourcereceipt"))

        executor = MigrationExecutor(connection)
        executor.migrate([CHAT_AFTER])
        self.assertLessEqual(NEW_CHAT_TABLES, set(connection.introspection.table_names()))
        self.assertIn("vol_badge_scan_idx", self.indexes("community_chat_volunteersourcereceipt"))
        apps = executor.loader.project_state([CHAT_AFTER]).apps
        State = apps.get_model("community_chat", "BadgeRuleState")
        Run = apps.get_model("community_chat", "BadgeDigestRun")
        State.objects.create(community="c", rule_id="events.first_checkin", rule_version=1,
                             initialised_at="2026-11-29T00:00:00Z")
        with self.assertRaises(IntegrityError), transaction.atomic():
            State.objects.create(community="c", rule_id="events.first_checkin", rule_version=2,
                                 initialised_at="2026-11-29T00:00:00Z")
        state = State.objects.get()
        self.assertEqual((state.cursor_mode, state.cursor_pk, state.live_from), ("shadow", None, None))
        Run.objects.create(community="c", local_date="2026-11-29", mode="shadow", payload={})
        with self.assertRaises(IntegrityError), transaction.atomic():
            Run.objects.create(community="c", local_date="2026-11-29", mode="live", payload={})

        executor = MigrationExecutor(connection)
        executor.migrate([CHAT_BEFORE])
        self.assertFalse(NEW_CHAT_TABLES & set(connection.introspection.table_names()))


class PointsAdminAdminTests(SimpleTestCase):
    def test_primary_portfolio_is_read_only_in_django_admin(self):
        from django.contrib import admin

        from roo.models import PointsAdmin

        self.assertIn("portfolio", admin.site._registry[PointsAdmin].readonly_fields)
