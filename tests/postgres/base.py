"""PostgreSQL test teardown for historical tables outside Django model state."""

from django.db.backends.postgresql.base import DatabaseWrapper as PostgreSQLWrapper
from django.db.backends.postgresql.operations import DatabaseOperations


class TestDatabaseOperations(DatabaseOperations):
    def sql_flush(self, style, tables, *, reset_sequences=False, allow_cascade=False):
        # PostgreSQL requires referencing tables in the same TRUNCATE even
        # when empty. Only include archives present at this migration point.
        if "core_user" in tables and not allow_cascade:
            archives = {
                "community_chat_wrappedrequest",
                "community_chat_wrappedevent",
                "community_chat_wrappedcleanup",
            }
            existing = self.connection.introspection.table_names(include_views=False)
            tables = [*tables, *sorted(archives.intersection(existing).difference(tables))]
        return super().sql_flush(
            style, tables, reset_sequences=reset_sequences, allow_cascade=allow_cascade,
        )


class DatabaseWrapper(PostgreSQLWrapper):
    ops_class = TestDatabaseOperations
