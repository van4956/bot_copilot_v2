\set ON_ERROR_STOP on

-- владелец задаёт проверенное имя основной базы через psql -v expected_db
begin;
set local search_path = pg_catalog;
set local lock_timeout = '10s';
select set_config('quordle.expected_db', :'expected_db', true) as guarded_db \gset

do $guard$
begin
    if current_database() <> current_setting('quordle.expected_db')
       or current_database() in ('copilot_quordle', 'template0', 'template1')
       or to_regclass('public.users') is null
       or to_regclass('public.cookbook') is null then
        raise exception 'Expected the primary Copilot database, not the game database';
    end if;
    if not exists (
        select 1 from pg_roles
        where rolname = 'quordle_runtime' and rolcanlogin and not rolsuper
          and not rolcreatedb and not rolcreaterole and not rolreplication and not rolbypassrls
    ) or exists (
        select 1 from pg_auth_members where member = 'quordle_runtime'::regrole
    ) then
        raise exception 'Expected a restricted standalone quordle_runtime role';
    end if;
    if not has_column_privilege('copilot_wordli', 'public.users', 'user_id', 'SELECT')
       or not has_column_privilege('copilot_wordli', 'public.users', 'locale', 'SELECT') then
        raise exception 'Expected the existing Wordli locale source';
    end if;
end;
$guard$;

-- только подключение и чтение языка по telegram id; без прав на другие поля
grant connect on database :"DBNAME" to quordle_runtime;
grant usage on schema public to quordle_runtime;
grant select (user_id, locale) on table public.users to quordle_runtime;

-- сверяем эффективные права, включая унаследованные от public
do $verify$
declare
    reader oid := 'quordle_runtime'::regrole;
    users_table oid := 'public.users'::regclass;
begin
    if not has_database_privilege(reader, current_database(), 'CONNECT')
       or not has_schema_privilege(reader, 'public', 'USAGE')
       or not has_column_privilege(reader, users_table, 'user_id', 'SELECT')
       or not has_column_privilege(reader, users_table, 'locale', 'SELECT')
       or has_database_privilege(reader, current_database(), 'CREATE')
       or exists (
           select 1 from pg_namespace n
           where n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
             and has_schema_privilege(reader, n.oid, 'CREATE')
       ) then
        raise exception 'Unexpected database, schema or locale privileges';
    end if;
    if exists (
        select 1 from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        where n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
          and case when c.relkind in ('r', 'p', 'v', 'm', 'f') then
              has_table_privilege(reader, c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
              or has_any_column_privilege(reader, c.oid, 'INSERT, UPDATE, REFERENCES')
              or (c.oid <> users_table and has_any_column_privilege(reader, c.oid, 'SELECT'))
              else false end
    ) or exists (
        select 1 from pg_attribute a
        where a.attrelid = users_table and a.attnum > 0 and not a.attisdropped
          and ((a.attname not in ('user_id', 'locale') and has_column_privilege(reader, users_table, a.attnum, 'SELECT'))
               or has_column_privilege(reader, users_table, a.attnum, 'SELECT WITH GRANT OPTION'))
    ) or exists (
        select 1 from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        where n.nspname !~ '^pg_'
          and case when c.relkind = 'S' then
              has_sequence_privilege(reader, c.oid, 'SELECT, USAGE, UPDATE')
              else false end
    ) then
        raise exception 'quordle_runtime has broader access to application data than expected';
    end if;
end;
$verify$;
commit;
