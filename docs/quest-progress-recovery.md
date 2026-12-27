# Quest progress schema checks and recovery

The admin change list, quest API and data access resource all use
`roo_questprogress`. An empty list is a valid result only when the table exists.
The add form can render even if the database cannot save a quest.

## Read-only checks

Run `python manage.py audit_roo_migrations` from the target environment.
Check `applied_identities`, `schema_groups.quest_progress` and `issues`.
Keep the full report private because it can include coworking booking IDs.
Adding quest markers changes the report fingerprint. Review any historical
attestation against the new report.

- If Django recorded [0011](../roo/migrations/0011_questprogress.py) but
  columns are missing, inspect the schema, database role, search path and
  physical relations before deciding on a repair.
- If the table exists without a migration record, review its origin and the
  applied history. Leave both unchanged until the difference is explained.
- If both are absent on a new database, inspect its migration plan. No
  targeted repair is indicated by that observation alone.

The audit checks column names. Verify types, nullability, the primary key,
the unique pair of Slack user ID and quest ID, and both indexes separately.

## Proposed recovery when the entire table is missing

1. Check historical backups in an isolated restore for the table and any
   existing progress. Identify the last known good copy or record that no
   history could be recovered. Confirm the intended data recovery with the
   owner before creating an empty table. Never infer progress from points.
2. If the migration is recorded, the relation is genuinely absent, and the
   owner approves a new migration, prepare a forward-only database repair
   after the current Roo migration leaf. Keep Django model state unchanged.
   Create only the missing table using its historical model, including its
   identity column, constraints and indexes. A complete schema must pass
   unchanged. Stop on partial or conflicting schema, missing history or a
   relation in an unexpected schema. Preserve existing migration records.
3. Test the exact approved migration on isolated missing, intact and partial
   schemas. Check that a repeat leaves data untouched. Never reverse the
   repair by dropping a populated table. A code rollback can keep the table.
4. Obtain separate production approval and verify a restorable backup
   before applying the reviewed plan. Restore historical rows only under a
   reviewed recovery plan that accounts for unique keys and sequence state.
5. Repeat the audit and inspect constraints. Verify authorised list, search
   and change pages, and denial for unauthorised users. Exercise increments
   and completion against synthetic records in the isolated test environment.
