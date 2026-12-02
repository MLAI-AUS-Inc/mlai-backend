-- Every other backend using this database must be accounted for and drained.
-- External network/credential fences must already be in place to prevent reconnection.
BEGIN READ ONLY;
SET LOCAL search_path TO pg_catalog;
SELECT json_build_object(
    'other_sessions', (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
        AND pid<>pg_backend_pid() AND backend_type IS DISTINCT FROM 'autovacuum worker'),
    'prepared_transactions', (SELECT count(*) FROM pg_prepared_xacts WHERE database=current_database()),
    'enabled_subscriptions', (SELECT count(*) FROM pg_subscription WHERE subdbid=(SELECT oid FROM pg_database
        WHERE datname=current_database()) AND subenabled)
);
ROLLBACK;
