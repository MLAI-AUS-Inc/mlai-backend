"""Prove migration 0038 creates the shared scheduler heartbeat table.

0038 is part of an append-only historical chain, and it is the migration that
owns ``ScheduledDiscoveryHeartbeat``. That table stays when the rest of the
chain's models are retired, so this test keeps the step covered.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


HEARTBEAT_TABLE = "roo_scheduleddiscoveryheartbeat"


class SchedulerHeartbeatMigrationTests(TransactionTestCase):
    migrate_from = ("roo", "0037_quarantine_legacy_office_manager_provenance")
    migrate_to = ("roo", "0038_office_manager_claim_generation")

    def setUp(self):
        super().setUp()
        self.leaf_nodes = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.leaf_nodes)
        super().tearDown()

    def _columns(self, table):
        with connection.cursor() as cursor:
            return {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, table
                )
            }

    def test_0038_adds_the_heartbeat_table(self):
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        self.assertNotIn(HEARTBEAT_TABLE, connection.introspection.table_names())

        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])
        self.assertIn(HEARTBEAT_TABLE, connection.introspection.table_names())
        self.assertEqual(
            self._columns(HEARTBEAT_TABLE),
            {
                "name",
                "last_started_at",
                "last_succeeded_at",
                "last_failed_at",
                "last_error",
                "updated_at",
            },
        )

        apps = executor.loader.project_state([self.migrate_to]).apps
        Heartbeat = apps.get_model("roo", "ScheduledDiscoveryHeartbeat")
        self.assertEqual(Heartbeat.objects.count(), 0)
        started = timezone.now()
        Heartbeat.objects.create(name="scheduled-discovery", last_started_at=started)
        self.assertEqual(
            Heartbeat.objects.get(pk="scheduled-discovery").last_started_at,
            started,
        )
