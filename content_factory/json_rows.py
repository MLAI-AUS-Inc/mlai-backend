"""Write one JSON column of many rows with one statement.

``bulk_update`` builds a CASE with a branch for every row. For the 500 rows of
one minute sweep, putting that statement together takes several times longer
than PostgreSQL needs to write them.
"""
from __future__ import annotations

import json

from django.db import connection


def save_json_rows(rows, field, *, batch_size=200) -> None:
    """Save ``field``, a JSON column, of ``rows`` of one model, and nothing else of them.

    Like ``bulk_update`` it touches no clock and sends no signal. The caller
    holds the row locks and its transaction. A database other than PostgreSQL
    keeps ``bulk_update``.
    """
    rows = list(rows)
    if not rows:
        return
    model = type(rows[0])
    if connection.vendor != "postgresql":
        model.objects.bulk_update(rows, [field], batch_size=batch_size)
        return
    meta, quote = model._meta, connection.ops.quote_name
    column = meta.get_field(field)
    sql = (f"UPDATE {quote(meta.db_table)} AS saved SET {quote(column.column)} = given.value::jsonb "
           f"FROM unnest(%s::bigint[], %s::text[]) AS given(pk, value) WHERE saved.{quote(meta.pk.column)} = given.pk")
    with connection.cursor() as cursor:
        for start in range(0, len(rows), batch_size):
            batch = rows[start:start + batch_size]
            cursor.execute(sql, [[row.pk for row in batch],
                                 [json.dumps(getattr(row, field), cls=column.encoder) for row in batch]])
