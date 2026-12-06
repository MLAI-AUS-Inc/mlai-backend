"""Extract small display or matching fields from large Pulse JSON columns."""

from django.db import connections
from django.db.models import F, JSONField
from django.db.models.expressions import RawSQL


class RunJSONProjection:
    """A fixed set of named JSON paths in the Pulse request or result."""

    def __init__(self, column, paths):
        self.column = column
        self.paths = paths
        self.alias = f"display_{column}"

    def annotate(self, queryset):
        db = connections[queryset.db]
        if db.vendor != "postgresql":
            return queryset.annotate(**{
                f"{self.alias}_{key}": F("__".join((self.column, *path))) for key, path in self.paths.items()
            })

        # Decompress the JSONB value once. OFFSET 0 keeps PostgreSQL from
        # inlining the expression into each path lookup. The empty-object
        # concatenation returns the expanded object without copying its keys.
        # A streaming subquery also avoids spooling large nested values to disk.
        pairs = ", ".join("%s::text, expanded.doc #> %s::text[]" for _ in self.paths)
        params = [value for key, path in self.paths.items() for value in (key, list(path))]
        column = db.ops.quote_name(self.column)
        sql = (f"SELECT jsonb_build_object({pairs}) "
               f"FROM (SELECT {column} || '{{}}'::jsonb AS doc OFFSET 0) AS expanded")
        return queryset.annotate(**{self.alias: RawSQL(sql, params, output_field=JSONField())})

    def read(self, row):
        if self.alias in row.__dict__:
            return getattr(row, self.alias) or {}
        return {key: getattr(row, f"{self.alias}_{key}") for key in self.paths}
