"""Rule ``founder.finance_connected`` (``pulse.numbers``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, live_engine, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class FinanceConnectedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.finance_connected"]
    query_budget = 6

    def create(self, user, at):
        return f.interval(f.external(user, at, "stripe")).pk

    def test_xero_and_bank_feeds_count_other_providers_and_errors_never_do(self):
        xero, bank = make_user(), make_user()
        f.external(xero, BASE, "xero", status="syncing")
        f.external(bank, BASE + timedelta(minutes=1), "bank_feed")
        f.external(make_user(), BASE, "notion")
        f.external(make_user(), BASE, "stripe", status="error")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [xero.pk, bank.pk])

    def test_disconnected_within_seven_days_revokes_but_later_keeps(self):
        from integrations.models import ExternalServiceConnection

        quick, late = make_user(), make_user()
        first = f.external(quick, BASE, "stripe")
        second = f.external(late, BASE + timedelta(minutes=1), "xero")
        live_engine(self.rule)
        from django.utils import timezone

        # Disconnect today. A later metadata edit must never change the result.
        f.stamp(f.interval(first), started_at=timezone.now() - timedelta(days=1))
        ExternalServiceConnection.objects.filter(pk__in=(first.pk, second.pk)).update(status="disconnected")
        ExternalServiceConnection.objects.filter(pk=first.pk).update(updated_at=timezone.now() + timedelta(days=30))
        f.reverse(self.rule)
        self.assertEqual(f.held_row("pulse.numbers", quick).metadata["revoked_reason"], "disconnected")
        self.assertEqual(f.held_row("pulse.numbers", late).status, "awarded")

    def test_reconnect_starts_a_new_interval_and_retry_cannot_move_the_close(self):
        from django.db import transaction
        from django.utils import timezone
        from integrations.models import BadgeConnectionInterval, ExternalServiceConnection
        from integrations.services.external_connectors import disconnect_external_connection

        member = make_user()
        row = f.external(member, timezone.now() - timedelta(days=2), "stripe")
        original = f.interval(row)
        with self.assertRaises(RuntimeError), transaction.atomic():
            disconnect_external_connection(member, row.pk)
            raise RuntimeError("rollback")
        self.assertEqual(f.interval(row).pk, original.pk)
        disconnect_external_connection(member, row.pk)
        original.refresh_from_db()
        first_end = original.ended_at
        self.assertIsNotNone(first_end)
        disconnect_external_connection(member, row.pk)
        original.refresh_from_db()
        self.assertEqual(original.ended_at, first_end)
        self.assertFalse(self.rule.still({member.pk}))
        ExternalServiceConnection.objects.filter(pk=row.pk).update(status="connected")
        second = f.interval(row)
        self.assertGreaterEqual(second.started_at, first_end)
        self.assertNotEqual(second.pk, original.pk)
        ExternalServiceConnection.objects.filter(pk=row.pk).update(status="syncing")
        self.assertEqual(BadgeConnectionInterval.objects.filter(source="external", source_id=row.pk).count(), 2)
        self.assertTrue(self.rule.still({member.pk}))

    def test_legacy_open_state_is_excluded_from_dating_and_recovers_on_live_cutover(self):
        from django.utils import timezone
        from community_chat.volunteer.badges.backfill import build_plan
        from community_chat.volunteer.badges import daily
        from community_chat.volunteer.badges.state import state_for
        from community_chat.volunteer.models import BadgeRuleState

        member = make_user()
        observed = f.interval(f.external(member, BASE, "stripe"))
        f.stamp(observed, observed_start=True)
        cutoff = BASE + timedelta(days=10)
        plan, _, summary = build_plan([self.rule], until=cutoff)
        self.assertEqual(summary["excluded"]["historical_date_unknown"], 1)
        self.assertFalse(plan["rows"])
        state = state_for(self.rule, cutoff)
        BadgeRuleState.objects.filter(pk=state.pk).update(live_from=cutoff)
        now = timezone.now()
        daily.run_rule(self.rule, now=now, until=now, auto_grant=True, tally=daily._Tally())
        self.assertEqual(f.held_row("pulse.numbers", member).metadata["awarded_on_source"], "noticed")

    def test_exact_seven_day_boundary_for_closed_intervals(self):
        from integrations.models import BadgeConnectionInterval

        member = make_user()
        captured = f.interval(f.external(member, BASE, "stripe"))
        boundary = BASE + timedelta(days=7)
        BadgeConnectionInterval.objects.filter(pk=captured.pk).update(ended_at=boundary - timedelta(microseconds=1))
        self.assertFalse(self.scan()[0])
        BadgeConnectionInterval.objects.filter(pk=captured.pk).update(ended_at=boundary)
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])


from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class ConnectionIntervalUpgradeTests(TransactionTestCase):
    def test_upgrade_snapshots_active_credentials_and_ignores_unknown_ends(self):
        from integrations.models import BadgeConnectionInterval

        before = ("integrations", "0053_studio_meetings_treasury")
        after = ("integrations", "0054_badge_connection_intervals")
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate([before])
        model = executor.loader.project_state([before]).apps.get_model("integrations", "ExternalServiceConnection")
        member = make_user()
        active = model.objects.create(user_id=member.pk, provider="stripe", status="connected")
        model.objects.create(user_id=member.pk, provider="xero", status="disconnected")
        model.objects.filter(user_id=member.pk).update(created_at=BASE, updated_at=BASE)
        MigrationExecutor(connection).migrate([after])
        record = BadgeConnectionInterval.objects.get(user_id=member.pk)
        self.assertEqual((record.source_id, record.observed_start, record.ended_at), (active.pk, True, None))
        self.assertGreater(record.started_at, BASE)
        model.objects.filter(pk=active.pk).update(status="disconnected")
        record.refresh_from_db()
        self.assertGreaterEqual(record.ended_at, record.started_at)
