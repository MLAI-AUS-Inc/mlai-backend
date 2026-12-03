-- Run through verify.py with psql -XqAt, only on a frozen source or isolated restore.
-- Each row is [object kind, qualified identity array, value]. Application rows stay in PostgreSQL.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path TO pg_catalog;
SET LOCAL row_security = off;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '10min';
SET LOCAL max_parallel_workers_per_gather = 0;
SELECT json_build_array('header', ARRAY[]::text[], 1);
SELECT json_build_array('provenance', ARRAY[]::text[], json_build_object('database', current_database(),
    'user', current_user, 'server_addr', inet_server_addr(), 'server_port', inet_server_port(),
    'version', current_setting('server_version'), 'started', pg_postmaster_start_time(), 'observed', clock_timestamp()));
\set user_schema 'n.nspname !~ ''^pg_'' AND n.nspname <> ''information_schema'''
-- Extension member objects are recreated by CREATE EXTENSION. Compare application-owned objects.
\set user_relation 'NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid=''pg_class''::regclass AND d.objid=c.oid AND d.objsubid=0 AND d.deptype=''e'')'

SELECT json_build_array('schema', ARRAY[n.nspname], true)
FROM pg_namespace n WHERE :user_schema;

SELECT json_build_array('relation', ARRAY[n.nspname, c.relname],
       json_build_array(c.relkind, c.relpersistence, c.relrowsecurity, c.relforcerowsecurity, c.relispartition))
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE :user_schema AND :user_relation AND c.relkind IN ('r','p','v','m','S','f');

SELECT json_build_array('column', ARRAY[n.nspname, c.relname, a.attname],
       json_build_array(row_number() OVER (PARTITION BY c.oid ORDER BY a.attnum),
           format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attidentity, a.attgenerated,
           a.attcollation::regcollation::text, encode(sha256(convert_to(pg_get_expr(def.adbin, def.adrelid), 'UTF8')), 'hex')))
FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
LEFT JOIN pg_attrdef def ON def.adrelid=a.attrelid AND def.adnum=a.attnum
WHERE :user_schema AND :user_relation AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped;

SELECT json_build_array('view', ARRAY[n.nspname, c.relname],
       encode(sha256(convert_to(pg_get_viewdef(c.oid, false), 'UTF8')), 'hex'))
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE :user_schema AND :user_relation AND c.relkind IN ('v','m');

SELECT json_build_array('constraint', ARRAY[n.nspname, c.relname, co.conname],
       json_build_array(co.contype, co.convalidated, co.condeferrable, co.condeferred,
         encode(sha256(convert_to(pg_get_constraintdef(co.oid, false), 'UTF8')), 'hex')))
FROM pg_constraint co JOIN pg_class c ON c.oid=co.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE :user_schema AND :user_relation;

SELECT json_build_array('index', ARRAY[n.nspname, c.relname, idx.relname],
       json_build_object('valid', i.indisvalid, 'ready', i.indisready, 'live', i.indislive,
           'definition', encode(sha256(convert_to(pg_get_indexdef(i.indexrelid), 'UTF8')), 'hex')))
FROM pg_index i JOIN pg_class c ON c.oid=i.indrelid JOIN pg_namespace n ON n.oid=c.relnamespace
JOIN pg_class idx ON idx.oid=i.indexrelid
WHERE :user_schema AND :user_relation;

SELECT json_build_array('sequence definition', ARRAY[n.nspname, c.relname],
       json_build_array(s.seqtypid::regtype::text, s.seqstart, s.seqincrement, s.seqmax,
           s.seqmin, s.seqcache, s.seqcycle))
FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE :user_schema AND :user_relation;

-- Identifiers and JSON strings are quoted separately. Never call nextval()/setval() here.
SELECT format('SELECT json_build_array(''sequence state'', ARRAY[%L,%L], json_build_array(last_value, is_called)) FROM %I.%I',
              n.nspname, c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
WHERE :user_schema AND :user_relation AND c.relkind='S'
ORDER BY n.nspname, c.relname
\gexec

-- Count local storage once per physical relation. A partitioned parent stores zero rows itself.
SELECT format('SELECT json_build_array(''row count'', ARRAY[%L,%L], count(*)) FROM ONLY %I.%I',
              n.nspname, c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
WHERE :user_schema AND :user_relation AND c.relkind IN ('r','p','m') AND c.relispopulated
ORDER BY n.nspname, c.relname
\gexec
SELECT json_build_array('row count', ARRAY[n.nspname, c.relname], 'unpopulated'::text)
FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
WHERE :user_schema AND :user_relation AND c.relkind='m' AND NOT c.relispopulated;
COMMIT;
SELECT json_build_array('complete', ARRAY[]::text[], 1);
